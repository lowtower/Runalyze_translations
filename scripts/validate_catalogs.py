#!/usr/bin/env python3
"""Validate the Runalyze XLIFF catalogs and report translation coverage."""

import argparse
from collections import Counter
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import subprocess
import sys

from lxml import etree

NS = {"x": "urn:oasis:names:tc:xliff:document:1.2"}
FILE_PATTERN = re.compile(r"(?P<domain>[\w+.-]+)\.(?P<locale>[\w-]+)\.xlf", re.ASCII)
FORMAT_TOKEN = re.compile(
    r"(?P<named>%[A-Za-z_][\w.-]*%)|(?P<escape>%%)"
    r"|%(?:(?P<position>[1-9]\d*)\$)?(?:[-+0]|'[^%])*\d*(?:\.\d+)?(?P<type>[bcdeEfFgGhHosuxX])"
)
INTERVAL = re.compile(r"^\s*(\{[-+\d.,\s]+\}|[\[\]][-+\d.,\sInf]+[\[\]])\s*")
PLURAL_COUNTS = {"pl": 3, "ru": 3, "sr": 3, "uk": 3, "sl": 4, "zh": 1}


@dataclass(frozen=True)
class Message:
    source: str
    target: str
    state: str
    source_inline: tuple
    target_inline: tuple
    location: str = field(compare=False)


class Markup(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("open", tag, tuple(sorted(attrs))))

    def handle_startendtag(self, tag, attrs):
        # HTML void elements render identically with or without a closing slash.
        self.handle_starttag(tag, attrs)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                       "link", "meta", "param", "source", "track", "wbr"}:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.tokens.append(("close", tag))


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def schema_from(path):
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    document = etree.parse(str(path), parser)
    for dependency in document.findall("{http://www.w3.org/2001/XMLSchema}import"):
        if dependency.get("namespace") == "http://www.w3.org/XML/1998/namespace":
            dependency.set("schemaLocation", "xml.xsd")
    return etree.XMLSchema(document)


def text_of(element):
    return "" if element is None else "".join(element.itertext())


def inline_codes(element):
    if element is None:
        return ()
    return tuple((child.tag, tuple(sorted(child.attrib.items())), inline_codes(child))
                 for child in element)


def locale_key(locale):
    return locale.lower().replace("-", "_")


def read_catalog(path, contents, schema, errors):
    name = FILE_PATTERN.fullmatch(Path(path).name)
    if not name:
        errors.append(f"{path}: expected <domain>.<locale>.xlf")
        return {}
    domain, locale = name.groups()
    locale = locale_key(locale)
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        document = etree.fromstring(contents, parser)
        if document.getroottree().docinfo.doctype:
            errors.append(f"{path}: remove the DOCTYPE from the XLIFF catalog")
            return {}
        if schema is not None:
            schema.assertValid(document)
    except (etree.XMLSyntaxError, etree.DocumentInvalid) as error:
        errors.extend(f"{path}:{entry.line}: {entry.message}" for entry in error.error_log)
        return {}

    catalog = {}
    for part in document.findall("x:file", NS):
        header = part.get("target-language", "")
        if locale_key(header) != locale:
            errors.append(f"{path}:{part.sourceline}: target-language {header!r} does not match {locale!r}")
        for unit in part.findall(".//x:trans-unit", NS):
            source = unit.find("x:source", NS)
            target = unit.find("x:target", NS)
            source_text = text_of(source)
            key = unit.get("resname") or source_text
            location = f"{path}:{unit.sourceline}"
            identity = (domain, locale, key)
            if identity in catalog:
                errors.append(f"{location}: duplicate translation key {key!r}")
                continue
            catalog[identity] = Message(
                source_text, text_of(target),
                target.get("state", "") if target is not None else "",
                inline_codes(source), inline_codes(target), location,
            )
    return catalog


def merge_catalogs(catalogs, errors):
    messages = {}
    for current in catalogs:
        for identity, entry in current.items():
            if identity in messages:
                errors.append(f"{entry.location}: duplicate domain, locale and key {identity!r}")
            messages[identity] = entry
    return messages


def load_baseline(root, revision):
    if set(revision) == {"0"}:
        return {}
    paths = git(root, "ls-tree", "-r", "-z", "--name-only", revision, "--", "xlf").split(b"\0")
    errors = []
    baseline = merge_catalogs(
        (read_catalog(path, git(root, "show", f"{revision}:{path}"), None, errors)
         for raw in paths if (path := raw.decode()).endswith(".xlf")),
        errors,
    )
    if errors:
        raise ValueError("Invalid baseline:\n" + "\n".join(errors))
    return baseline


def format_signature(text):
    named = Counter()
    arguments = Counter()
    next_argument = 1
    escapes = 0
    for token in FORMAT_TOKEN.finditer(text):
        if token["named"]:
            named[token["named"]] += 1
        elif token["escape"]:
            escapes += 1
        else:
            position = int(token["position"]) if token["position"] else next_argument
            arguments[(position, token["type"])] += 1
            if token["position"] is None:
                next_argument += 1
    return named, arguments, escapes


def markup_signature(text):
    parser = Markup()
    # Legacy messages use both literal HTML tags and entity-escaped HTML.
    parser.feed(unescape(text))
    parser.close()
    return parser.tokens


def plural_pairs(source, target, locale):
    if "%count%" not in source or "|" not in source.replace("||", ""):
        return [(source, target)]
    source_forms = re.split(r"(?<!\|)\|(?!\|)", source)
    target_forms = re.split(r"(?<!\|)\|(?!\|)", target)
    if any(INTERVAL.match(form) for form in source_forms):
        selectors = [INTERVAL.match(form)[1] if INTERVAL.match(form) else "" for form in source_forms]
        target_selectors = [INTERVAL.match(form)[1] if INTERVAL.match(form) else "" for form in target_forms]
        if selectors != target_selectors:
            raise ValueError("Symfony plural intervals differ from the source")
        return list(zip(source_forms, target_forms))
    count = PLURAL_COUNTS.get(locale.split("_", 1)[0], 2)
    if len(target_forms) != count or any(not part.strip() for part in target_forms):
        raise ValueError(f"expected {count} non-empty Symfony plural forms for {locale}")
    if len(source_forms) == count:
        return list(zip(source_forms, target_forms))
    return [(source_forms[0] if index == 0 else source_forms[-1], part)
            for index, part in enumerate(target_forms)]


def validate_message(identity, message, baseline, messages, errors):
    prior = baseline.get(identity)
    if message == prior:
        return
    domain, locale, key = identity
    def fail(reason):
        errors.append(f"{message.location}: {reason} for {key!r}")

    if not key.strip() or not message.source.strip():
        fail("empty translation key or source")
        return
    if prior is None:
        english = messages.get((domain, "en", key))
        if english is None or not english.source.strip():
            fail("new entry requires an English source in the same domain")
    if not message.target.strip():
        return
    try:
        pairs = plural_pairs(message.source, message.target, locale)
    except ValueError as error:
        fail(str(error))
        return
    if any(format_signature(source) != format_signature(target) for source, target in pairs):
        fail("named placeholders or printf arguments differ from the source")
    if (message.source_inline != message.target_inline
            or any(markup_signature(source) != markup_signature(target) for source, target in pairs)):
        fail("HTML markup or XLIFF inline codes differ from the source")


def missing_keys(messages, domain, locale):
    """Keys of the English catalog that have no finished text in the given locale."""
    def entries(language):
        return {key: entry for (entry_domain, entry_locale, key), entry in messages.items()
                if (entry_domain, entry_locale) == (domain, language) and key.strip()}
    translated = {key for key, entry in entries(locale).items()
                  if entry.target.strip() and entry.state != "needs-translation"}
    return sorted(entries("en").keys() - translated)


def require_complete(messages, locales, errors):
    for domain in sorted({domain for domain, _, _ in messages}):
        for locale in map(locale_key, locales):
            errors.extend(f"xlf/{domain}.{locale}.xlf: missing translation for {key!r}"
                          for key in missing_keys(messages, domain, locale))


def write_summary(messages):
    lines = ["## XLIFF translation coverage", "",
             "| Domain | Locale | Missing targets | Needs review |",
             "| --- | --- | ---: | ---: |"]
    counts = {}
    for (domain, locale, key), entry in messages.items():
        if key.strip():
            counts.setdefault((domain, locale), {})[key] = entry
    for (domain, locale), entries in sorted(counts.items()):
        english = counts.get((domain, "en"), {})
        missing = len(english.keys() - entries.keys())
        missing += sum(not entry.target.strip() or entry.state == "needs-translation" for entry in entries.values())
        review = sum(entry.state.startswith("needs-review") for entry in entries.values())
        lines.append(f"| {domain} | {locale} | {missing} | {review} |")
    old_empty = sum(not key.strip() for _, _, key in messages)
    if old_empty:
        lines.extend(["", f"Empty legacy keys: {old_empty}."])
    output = "\n".join(lines) + "\n"
    print(output, end="")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as file:
            file.write(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--base", required=True, help="Git commit containing the existing catalog entries")
    parser.add_argument("--schema", type=Path, required=True, help="Symfony XLIFF 1.2 schema, next to xml.xsd")
    parser.add_argument("--require-complete", action="append", default=[], metavar="LOCALE",
                        help="Fail if this locale lacks a text of the English catalog, can be repeated")
    args = parser.parse_args()
    errors = []
    try:
        baseline = load_baseline(args.root, args.base)
        schema = schema_from(args.schema.absolute())
        paths = sorted((args.root / "xlf").rglob("*.xlf"))
        if not paths:
            raise ValueError("No XLIFF catalogs found.")
        messages = merge_catalogs(
            (read_catalog(path.relative_to(args.root).as_posix(), path.read_bytes(), schema, errors)
             for path in paths),
            errors,
        )
        if not errors:
            for identity, entry in messages.items():
                validate_message(identity, entry, baseline, messages, errors)
            require_complete(messages, args.require_complete, errors)
        write_summary(messages)
    except (OSError, ValueError, subprocess.CalledProcessError, etree.XMLSchemaParseError) as error:
        errors.append(str(error))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Validated {len(paths)} XLIFF catalogs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
