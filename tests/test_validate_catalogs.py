from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import validate_catalogs as validator  # noqa: E402


def catalog(units, language="de", doctype=""):
    return f"""<?xml version="1.0" encoding="utf-8"?>{doctype}
<xliff xmlns="urn:oasis:names:tc:xliff:document:1.2" version="1.2">
  <file source-language="en" target-language="{language}" datatype="plaintext" original="not.available">
    <body>{units}</body>
  </file>
</xliff>""".encode()


def unit(source, target, state="translated"):
    return (f'<trans-unit id="{source}" resname="{source}"><source>{source}</source>'
            f'<target state="{state}">{target}</target></trans-unit>')


def read(contents, path="xlf/messages.de.xlf"):
    errors = []
    return validator.read_catalog(path, contents, None, errors), errors


def message(source, target, state="translated"):
    return validator.Message(source, target, state, (), (), "xlf/messages.de.xlf:1")


class ReadCatalogTest(unittest.TestCase):
    def test_reads_the_messages_with_their_state(self):
        messages, errors = read(catalog(unit("Rest days", "Ruhetage", "needs-review-translation")))

        self.assertEqual([], errors)
        entry = messages[("messages", "de", "Rest days")]
        self.assertEqual(("Ruhetage", "needs-review-translation"), (entry.target, entry.state))

    def test_accepts_a_region_written_with_hyphen_or_underscore(self):
        _, errors = read(catalog("", "de-AT"), "xlf/messages.de_AT.xlf")

        self.assertEqual([], errors)

    def test_rejects_invalid_catalogs(self):
        cases = {
            "duplicate translation key": (catalog(unit("Pace", "Tempo") * 2), "xlf/messages.de.xlf"),
            "does not match": (catalog("", "fr"), "xlf/messages.de.xlf"),
            "expected <domain>.<locale>.xlf": (catalog(""), "xlf/messages.xlf"),
            "remove the DOCTYPE": (catalog("", doctype="<!DOCTYPE xliff>"), "xlf/messages.de.xlf"),
            "Opening and ending tag mismatch": (b"<xliff><file></xliff>", "xlf/messages.de.xlf"),
        }
        for reason, (contents, path) in cases.items():
            with self.subTest(reason):
                _, errors = read(contents, path)
                self.assertIn(reason, "\n".join(errors))


class ValidateMessageTest(unittest.TestCase):
    def validate(self, source, target, locale="de", baseline=None, english=True):
        identity = ("messages", locale, source)
        entry = message(source, target)
        messages = {identity: entry}
        if english:
            messages[("messages", "en", source)] = message(source, source)
        errors = []
        validator.validate_message(identity, entry, baseline or {}, messages, errors)
        return "\n".join(errors)

    def test_accepts_matching_translations(self):
        cases = [
            ("Hello %name%", "Hallo %name%", "de"),
            ("%s of %d", "%2$d von %1$s", "de"),
            ("100 %% of <b>all</b>", "100 %% von <b>allen</b>", "de"),
            ("line<br>break", "Zeilen<br/>umbruch", "de"),
            ("One day|%count% days", "Ein Tag|%count% Tage", "de"),
            ("%count% day|%count% days", "%count% dzień|%count% dni|%count% dni", "pl"),
            ("{0} none|[1,Inf[ %count% days", "{0} keine|[1,Inf[ %count% Tage", "de"),
            ("Not translated yet", "", "de"),
        ]
        for source, target, locale in cases:
            with self.subTest(source):
                self.assertEqual("", self.validate(source, target, locale))

    def test_rejects_translations_that_break_the_message(self):
        cases = [
            ("Hello %name%", "Hallo %nmae%", "placeholders"),
            ("%s of %d", "%d von %s", "placeholders"),
            ("<b>all</b>", "<b>alle", "HTML markup"),
            ('<a href="/help">Help</a>', '<a href="/hilfe">Hilfe</a>', "HTML markup"),
            ("One day|%count% days", "%count% Tage", "plural forms"),
            ("{0} none|[1,Inf[ %count% days", "{0} keine|[2,Inf[ %count% Tage", "plural intervals"),
        ]
        for source, target, reason in cases:
            with self.subTest(source):
                self.assertIn(reason, self.validate(source, target))

    def test_rejects_a_new_message_without_english_source(self):
        self.assertIn("requires an English source", self.validate("Pace", "Tempo", english=False))

    def test_ignores_an_unchanged_legacy_message(self):
        baseline = {("messages", "de", "Hello %name%"): message("Hello %name%", "Hallo")}

        self.assertEqual("", self.validate("Hello %name%", "Hallo", baseline=baseline))


class RequireCompleteTest(unittest.TestCase):
    def missing(self, german):
        messages = {("messages", "en", "Pace"): message("Pace", "Pace"), **german}
        errors = []
        validator.require_complete(messages, ["de"], errors)
        return errors

    def test_accepts_a_translated_message_that_needs_a_review(self):
        entry = message("Pace", "Tempo", "needs-review-translation")

        self.assertEqual([], self.missing({("messages", "de", "Pace"): entry}))

    def test_rejects_an_absent_empty_or_unfinished_message(self):
        identity = ("messages", "de", "Pace")
        for german in ({}, {identity: message("Pace", "")},
                       {identity: message("Pace", "Pace", "needs-translation")}):
            with self.subTest(german):
                self.assertEqual(["xlf/messages.de.xlf: missing translation for 'Pace'"], self.missing(german))


class LoadBaselineTest(unittest.TestCase):
    def test_reads_the_committed_catalogs_instead_of_the_working_tree(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "xlf" / "messages.de.xlf"
            path.parent.mkdir()
            path.write_bytes(catalog(unit("Pace", "Tempo")))
            for command in (["init", "--quiet"], ["add", "."],
                            ["-c", "user.name=test", "-c", "user.email=test@example.org",
                             "-c", "commit.gpgsign=false", "commit", "--quiet", "--message", "Add catalog"]):
                subprocess.check_call(["git", "-C", directory, *command])
            path.write_bytes(catalog(unit("Pace", "Geändert")))

            baseline = validator.load_baseline(root, "HEAD")

        self.assertEqual("Tempo", baseline[("messages", "de", "Pace")].target)

    def test_has_no_baseline_for_the_first_push_of_a_branch(self):
        self.assertEqual({}, validator.load_baseline(Path.cwd(), "0" * 40))


if __name__ == "__main__":
    unittest.main()
