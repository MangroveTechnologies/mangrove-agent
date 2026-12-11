"""Detect wallet secrets in MCP tool arguments and results.

This is the server-side counterpart of ``.claude/hooks/block-wallet-secrets.sh``.
That hook only runs inside Claude Code. Every MCP client (Claude Code, the
command client ``scripts/local_mcp_bridge.py`` used by Codex, Grok, Grok Bot
and Perplexity, the restricted launcher, and any remote MCP client) reaches
the agent through ``PricedFastMCP.call_tool``, which applies these checks.

Secret shapes:

- EVM private key: 64 hex characters, with or without a ``0x`` or ``0X``
  prefix. ``wallet_manager.import_wallet`` accepts both forms, and the bare
  form is what MetaMask's "Show private key" displays.
- BIP-39 recovery phrase: consecutive words from the English BIP-39 list,
  read from the repository copy ``.claude/hooks/bip39-english.txt`` when it is
  present, so the client hooks start without importing ``eth_account``, and
  otherwise from ``eth_account`` (a runtime dependency, present in the Docker
  image, which excludes ``.claude/``). A test keeps the two lists identical.
- XRPL family seed: ``s`` followed by 28 base58 characters (``sEd`` for Ed25519).
- EVM private key as an integer: a JSON integer, or a run of 58 to 78 decimal
  digits, whose value is a valid secp256k1 scalar of at least 2**192. Token
  amounts stay far below that bound (10**30 is 1e12 tokens at 18 decimals),
  and an unlimited approval (2**256 - 1) is above the curve order.

Field names are normalized before matching: lowercased, with every character
other than a letter or digit removed, so ``privateKey``, ``PRIVATE_KEY``,
``private-key`` and ``private_key`` are the same field. A field is key-named
when its normalized name is in ``KEY_FIELD_NAMES``, contains one of
``KEY_FIELD_MARKERS``, or has a name segment in ``KEY_FIELD_SEGMENTS``
(``order_seed``, ``seedHex``). Segments are the snake, kebab and camel case
parts of the name.

Arguments (``find_in_arguments``):

1. A key-named field, or ``vault_token``, is refused when its value holds any
   secret shape: 64 hex characters with or without ``0x``, a run of 12 or more
   BIP-39 words (no checksum needed), an XRPL seed, or an integer key. A vault
   token is a 22-character URL-safe handle, so a key-shaped one is a pasted
   secret.
2. Any string is refused when it holds an XRPL seed or a recovery phrase
   (``has_recovery_phrase``): a window of 12, 15, 18, 21 or 24 consecutive
   BIP-39 words that has a valid BIP-39 checksum, or that is not in
   alphabetical order and repeats no word (12 or 15 words) or at most one
   word (18 to 24 words). A phrase with a mistyped word or a bad checksum is
   therefore still refused, and a checksum-valid phrase is refused whatever
   its order or repeats. Words are the letter runs of the text, so a phrase
   separated by spaces, commas, hyphens, newlines or list numbers (``1. word
   2. word``) is found, also with other wordlist words around it. Words
   joined by an underscore or a case change (``word_word``, ``wordWord``)
   also form runs, but a window that crosses such a join counts only with a
   valid checksum and at most one repeated word in four, so ``snake_case`` and
   ``camelCase`` identifiers do not count. A phrase written with no separator
   at all between its words (``abandonability...``) is found when a run of
   36 or more ASCII letters that is not made only of the hex letters a-f
   holds a stretch that splits into 12 or more consecutive wordlist words
   (``_concatenated_phrase``, one linear pass, case-insensitive, no
   checksum), whatever letters, digits or other characters surround it.
   Digits, other characters and non-ASCII letters end a run, and no run is
   skipped for its length. A stretch whose words are camelCase or
   PascalCase tokens, apart from at most two at its ends, is left to the
   case-split reading above, which requires the checksum, so long
   identifiers do not count.
   This scan catches accidental exposure of secrets in ordinary text; it is
   not the boundary that keeps wallet secrets out of reach of the agent. Text
   that is not ASCII is NFKC-normalized and read with invisible characters
   both removed and as spaces. The string values of the arguments are also
   joined in order and scanned the same way, which finds a phrase passed as
   a list of words or split across fields. Strategy prose made of
   wordlist words repeats them (``price above average, volume above
   average``), so it counts only when one of its windows happens to pass the
   checksum (about 1 in 16 per 12-word window). An excerpt of the wordlist
   itself (consecutive wordlist entries) is not counted. A phrase with a wrong
   word is missed only when it also repeats a word: about 3% of 12-word and
   5% of 15-word phrases, under 1% from 18 words. One call evaluates at most
   ``_WINDOW_BUDGET`` window starts and checksums, each charged before it is
   evaluated (a window start covers at most 24 words); text needing more is
   refused as a possible phrase. The scan is therefore linear in the input
   size with a fixed cap on window work, and fails closed at the cap. The
   no-separator pass is linear without a cap, at most six word lookups per
   letter.
3. Any other string is refused when it holds 64 hex characters, with or
   without ``0x``, embedded in text (``"import my wallet 0x..."``) or anywhere
   in a free-text field (``PROSE_FIELD_NAMES``, such as ``query`` or
   ``description``). Because 32-byte identifiers have the same shape, a value
   passes when its field is named for a hash or identifier (a name segment in
   ``_IDENTIFIER_SEGMENTS`` or a normalized name in ``_HASH_WORDS``, and no
   key-named part), when it is the whole value of a field that is not free
   text (a transaction hash, definition or config hash, order id or sha256
   digest), or when one of the three words before it labels it as a hash
   (``tx``, ``transaction``, ``hash``, ``block``, ``digest``, ``order`` and
   similar, ``_HASH_WORDS``) and none of them is a key word such as ``key``
   or ``seed``. Integer keys follow the same rules, except that a whole
   decimal value is refused unless its field is an identifier.
4. A string that parses as JSON is walked as a structure and also scanned as
   raw text: a key-named field whose raw value is a secret shape, which the
   parser can hide behind a later duplicate key, and any 64-hex or integer key
   in the text that is not one of the parsed string values (a key used as an
   object key, for example), unless it is labelled as a hash.

Results (``find_in_result``): only key-named fields count, because results
routinely carry transaction hashes. JSON carried as text content is parsed
and walked, and its raw text is then scanned like any other text. Text that
names a key field (quoted with ``"`` or ``'``) is withheld when the field's
raw value is a secret shape, when a ``0x`` key appears anywhere in it without
a hash label and is not the value of a field named exactly as a public hash
(``approval_tx``, ``tx_hash``; ``_ATTRIBUTED_HASH_FIELDS``), or when it also
holds an XRPL seed or a recovery phrase (rule 2).

Errors (``redact_error``): an error message has every argument value it
repeats removed, and is withheld when what remains holds a secret shape.

Client hooks (``scan_hook_content``): ``scripts/wallet_secret_guard.py``
adapts this module to Claude Code and Codex hook events. Hook content (prompts,
shell and file tool input, stdout, stderr, errors) is not a structured MCP
payload, so it gets a strict, shape-preserving scan with the same secret
shapes and wordlist: every string and number is checked for any 64-hex value,
integer key or XRPL seed, and for a recovery phrase by rule 2 of the argument
scan (``has_recovery_phrase``); below a key-named field any 12-word run counts,
as in ``find_in_text``. Dictionary keys are checked too, and the string values
of the whole content are joined and checked for a phrase spread across them
(``phrase_across_values``). A string that parses as JSON (duplicate keys refused) is
scanned parsed and again as raw text with exempted values removed, so a parser
difference fails closed. A key-named ancestor removes every exemption. The
only exemptions are:

- an exact HTTPS ``/tx/0x...`` link with no query or fragment on an
  allowlisted explorer host, in a ``url``-like field;
- the single hash argument of a strict JSON-RPC 2.0 ``eth_getTransactionByHash``
  or ``eth_getTransactionReceipt`` request that is the dictionary naming an
  allowlisted RPC host in its ``url`` or ``endpoint`` field, one of that
  dictionary's field values (a dictionary or JSON text), or an element of a
  batch list there; a request nested deeper gets no exemption;
- tool output and errors: a line holding only a hash label and one 64-hex
  value (``Transaction hash: 0x...``), with spaces or tabs only;
- structured MCP tool results: a 64-hex value that is the whole value of a
  public-hash field (``tx_hash``, ``block_hash``, ``sha256`` and similar), or
  the SHA-256 ``version`` in a server skill document's metadata.

Label words in free text never exempt a value in hook content.

Image bytes in tool output (``scan_image_blocks``): the hook adapter reads an
image block that the host shows as an image as bytes, not as base64 text,
because the XRPL seed pattern often matches random base64. The decoded bytes,
read as Latin-1 text, get the hook text scan, so a secret written into image
metadata is found. The block's base64 is replaced by the withheld marker
before the output scan, and its other fields are scanned as usual. Only these
blocks qualify: the top-level Claude Code ``Read`` result (``file.base64``),
and in the top-level list or the top-level ``content`` list, a Messages API
block (``source.data`` with ``source.type`` ``base64``) or an MCP block
(``data`` with ``mimeType``). Each has ``type`` ``image``, a PNG, JPEG, GIF or
WebP media type, and strict base64 data (no other characters) whose bytes
begin with one of those formats' signatures. An image-shaped value anywhere
else, such as in ``structuredContent`` or in JSON text, is scanned as text, as
are prompts and tool input.

``hook_raw_text_hit`` is the linear fallback for hook content too large or too
deeply nested to walk: it scans serialized JSON text, with escapes read as
spaces, for the same shapes, and checks the raw value of every key-named field.
It allows none of the exemptions above; for tool output it reads the content
after image bytes are removed.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import unicodedata
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

EVM_KEY = "evm_private_key"
MNEMONIC = "bip39_mnemonic"
XRPL_SEED = "xrpl_family_seed"

LABELS = {
    EVM_KEY: "an EVM private key",
    MNEMONIC: "a BIP-39 recovery phrase",
    XRPL_SEED: "an XRPL family seed",
}

_HEX_KEY_RE = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_DECIMAL_KEY_RE = re.compile(r"(?<![0-9A-Za-z.])[0-9]{58,78}(?![0-9A-Za-z.])")
_XRPL_SEED_RE = re.compile(
    r"(?<![a-zA-Z0-9])s(?:Ed[1-9A-HJ-NP-Za-km-z]{28}|[1-9A-HJ-NP-Za-km-z]{28})(?![a-zA-Z0-9])"
)
_WORD_RE = re.compile(r"[a-z]+")
# A place where the case-split reading differs from the plain one.
_CASE_CHANGE_RE = re.compile(r"[a-z][A-Z]|[A-Z][A-Z][a-z]")
# Letter runs, split at lower-to-upper case changes (``inputToken`` is two words).
_CASED_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
# Characters that render as nothing; a phrase may carry them inside or between words.
_INVISIBLE_RE = re.compile("[\u00ad\u180e\u200b-\u200f\u2060-\u2064\ufeff]")
_LETTERS_RE = re.compile(r"[A-Za-z]+")
_MIN_WORD, _MAX_WORD = 3, 8
_LETTER_RUN_RE = re.compile(r"[A-Za-z]{36,}")  # 12 words of at least 3 letters
_NON_HEX_LETTER_RE = re.compile(r"[g-z]")
_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
_NORMALIZE_RE = re.compile(r"[^a-z0-9]")
_SEGMENT_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_QUOTED_FIELD_RE = re.compile(r"""["']([A-Za-z0-9_\-]{1,64})["']\s*[:=]""")
_VALUE_PREFIX_RE = re.compile(r"""[\s"'{\[]*""")
_PREFIXED_KEY_RE = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{64}(?![0-9A-Za-z])")
_ATTRIBUTED_RE = re.compile(r"""["']([A-Za-z0-9_\-]{1,64})["']\s*[:=]\s*["']?\s*$""")
_MNEMONIC_RUN = 12
_MNEMONIC_LENGTHS = (12, 15, 18, 21, 24)
_MNEMONIC_LENGTH_SET = frozenset(_MNEMONIC_LENGTHS)
# Repeated words a recovery-phrase window may hold without a valid checksum,
# for 12-15 and for 18-24 words.
_PLAIN_REPEATS_SHORT, _PLAIN_REPEATS_LONG = 0, 1
# secp256k1 group order; a private key is an integer in [1, n).
_SECP256K1_N = int("FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141", 16)
# Smallest integer treated as a key. A random key is below it with probability 2**-64.
_MIN_INT_KEY = 1 << 192
# Characters read before a match for hash labels, and before a 0x value for its field name.
_LOOKBACK_CHARS = 256
_ATTRIBUTION_CHARS = 80
# Window starts and checksums one scan may evaluate before refusing the text as a possible phrase.
_WINDOW_BUDGET = 50_000
# Longest error message scanned and returned by redact_error.
_ERROR_CHARS = 4000
_ERROR_ECHOES = 100
_ERROR_VALUE_CHARS = 4096  # values up to this long are redacted whole at the cut
_ERROR_VALUES = 1000

# Normalized field names that carry key material.
KEY_FIELD_NAMES = frozenset({
    "privatekey", "privkey", "pk", "secretkey", "seed", "seedphrase", "secret",
    "mnemonic", "mnemonicphrase", "recoveryphrase", "secretrecoveryphrase",
    "walletsecret", "masterkey", "key", "signingkey", "walletkey",
})
# A normalized field name containing one of these is also key-named,
# for example ``evm_private_key`` or ``walletMnemonic``.
KEY_FIELD_MARKERS = (
    "privatekey", "privkey", "secretkey", "seedphrase", "mnemonic",
    "recoveryphrase", "walletsecret", "masterkey", "signingkey",
)
# A field name with one of these segments is also key-named, for example ``order_seed``.
KEY_FIELD_SEGMENTS = frozenset({"seed", "secret", "mnemonic", "privkey", "passphrase"})
# Key-named in tool arguments only: import_wallet takes the vault token there.
_ARGUMENT_KEY_FIELDS = frozenset({"vaulttoken"})
# Normalized free-text argument fields; a 64-hex value here is never an identifier.
PROSE_FIELD_NAMES = frozenset({
    "query", "q", "xquery", "description", "text", "message", "prompt", "note",
    "notes", "content", "question", "userintent", "why", "term", "topic", "input",
})
# Normalized words that label the 64-hex value after them as a public hash.
_HASH_WORDS = frozenset({
    "tx", "txn", "txid", "txhash", "transaction", "transactionhash", "hash",
    "blockhash", "block", "digest", "sha256", "checksum", "receipt", "order",
    "orderid", "orderhash", "id", "definitionhash", "confighash",
})
# Field name segments that name a hash or identifier.
_IDENTIFIER_SEGMENTS = frozenset({"hash", "digest", "txid", "txhash", "id", "ids", "tx", "txn", "checksum", "sha"})
# Normalized field names whose 0x value in result text is a public hash (exact match only).
_ATTRIBUTED_HASH_FIELDS = _HASH_WORDS | frozenset({
    "approvaltx", "approvaltxhash", "swaptx", "swaptxhash", "lasttx", "lasttxhash",
    "sourceconfighash", "codehash", "requesthash", "contractdigest",
})
# Normalized words that, among the words before a value, cancel a hash label.
# ``key`` alone is excluded because exchange asset keys (``"key": "XXBT"``) are common.
_KEY_CONTEXT_WORDS = frozenset({"private", "privatekey", "privkey", "secret", "secretkey", "seed",
                                "seedphrase", "mnemonic", "recoveryphrase", "signingkey", "masterkey"})
_HASH_CONTEXT_WORDS = 3
_KEY_CONTEXT_SPAN = 5


def normalize_field(name: str) -> str:
    return _NORMALIZE_RE.sub("", name.lower())


def _segments(name: str) -> list[str]:
    return [part.lower() for part in _SEGMENT_RE.findall(name)]


@lru_cache(maxsize=4096)
def is_key_field(name: str | None, *, arguments: bool = False) -> bool:
    """True when a field name, after normalization or by one of its segments, names key material."""
    if name is None:
        return False
    norm = normalize_field(name)
    if norm in KEY_FIELD_NAMES or (arguments and norm in _ARGUMENT_KEY_FIELDS):
        return True
    if any(marker in norm for marker in KEY_FIELD_MARKERS):
        return True
    return any(segment in KEY_FIELD_SEGMENTS for segment in _segments(name))


@lru_cache(maxsize=4096)
def _is_identifier_field(name: str) -> bool:
    """A field named for a hash or identifier, with no key-named part."""
    if is_key_field(name, arguments=True):
        return False
    if normalize_field(name) in _HASH_WORDS:
        return True
    return any(segment in _IDENTIFIER_SEGMENTS for segment in _segments(name))


def _is_int_key(value: int) -> bool:
    return _MIN_INT_KEY <= value < _SECP256K1_N


def _decimal_keys(text: str):
    for match in _DECIMAL_KEY_RE.finditer(text):
        if _is_int_key(int(match.group(0))):
            yield match


_REPOSITORY_WORDLIST = Path(__file__).resolve().parents[3] / ".claude" / "hooks" / "bip39-english.txt"


def _wordlist_text() -> str:
    """The repository copy when present (the hooks then never import ``eth_account``), else ``eth_account``'s."""
    if _REPOSITORY_WORDLIST.is_file():
        return _REPOSITORY_WORDLIST.read_text("utf-8")
    return (resources.files("eth_account.hdaccount") / "wordlist" / "english.txt").read_text("utf-8")


@lru_cache(maxsize=1)
def _bip39_list() -> tuple[str, ...]:
    words = tuple(word.strip() for word in _wordlist_text().splitlines() if word.strip())
    if len(words) != 2048:
        raise ValueError("BIP-39 wordlist must hold 2048 words")
    return words


@lru_cache(maxsize=1)
def bip39_words() -> frozenset[str]:
    return frozenset(_bip39_list())


@lru_cache(maxsize=1)
def _bip39_index() -> dict[str, int]:
    return {word: position for position, word in enumerate(_bip39_list())}


def _checksum_matches(value: int, count: int) -> bool:
    """``value`` packs ``count`` 11-bit word indexes; True when its checksum bits are correct."""
    checksum_bits = count // 3
    entropy = (value >> checksum_bits).to_bytes((count * 11 - checksum_bits) // 8, "big")
    expected = hashlib.sha256(entropy).digest()[0] >> (8 - checksum_bits)
    return expected == value & ((1 << checksum_bits) - 1)


def bip39_checksum_valid(words: list[str] | tuple[str, ...]) -> bool:
    """True when ``words`` is an English BIP-39 phrase of 12-24 words with a valid checksum."""
    count = len(words)
    if count not in _MNEMONIC_LENGTH_SET:
        return False
    index = _bip39_index()
    value = 0
    for word in words:
        position = index.get(word)
        if position is None:
            return False
        value = (value << 11) | position
    return _checksum_matches(value, count)


def _word_runs(text: str) -> list[list[str]]:
    """Maximal runs of consecutive BIP-39 words in ``text``."""
    words = bip39_words()
    runs: list[list[str]] = []
    run: list[str] = []
    for token in _WORD_RE.findall(text.lower()):
        if token in words:
            run.append(token)
            continue
        if run:
            runs.append(run)
        run = []
    if run:
        runs.append(run)
    return runs


def _text_variants(text: str) -> list[str]:
    """``text`` as scanned for phrases: ASCII text as is; other text NFKC-normalized
    (fullwidth letters become ASCII), once with invisible characters removed and
    once with them read as spaces."""
    if text.isascii():
        return [text]
    normalized = unicodedata.normalize("NFKC", text)
    if not _INVISIBLE_RE.search(normalized):
        return [normalized]
    return [_INVISIBLE_RE.sub("", normalized), _INVISIBLE_RE.sub(" ", normalized)]


def has_mnemonic(text: str) -> bool:
    """A run of at least 12 BIP-39 words; no checksum (the hook's rule)."""
    return any(len(run) >= _MNEMONIC_RUN for variant in _text_variants(text) for run in _word_runs(variant))


def _phrase_runs(text: str, *, case_split: bool):
    """Runs of BIP-39 words as (words, joined) pairs.

    Without ``case_split``, words are the letter runs of the lowercased text,
    whatever their case (``aBaNdOn`` is ``abandon``). With it, a letter run is
    also split where a lowercase letter meets an uppercase one (``wordWord``).
    ``joined[i]`` is True when word ``i`` meets the word before it without a
    plain separator: across an underscore (``word_word``) or at a case change.
    Any other non-letter text separates words without ending the run; a
    non-wordlist word ends it.
    """
    words = bip39_words()
    run: list[str] = []
    joined: list[bool] = []
    end = 0
    if not case_split:
        text = text.lower()
    for match in (_CASED_WORD_RE if case_split else _WORD_RE).finditer(text):
        token = match.group(0).lower()
        gap_joined = match.start() == end or "_" in text[end:match.start()]
        end = match.end()
        if token in words:
            joined.append(bool(run) and gap_joined)
            run.append(token)
            continue
        if len(run) >= _MNEMONIC_RUN:
            yield run, joined
        run, joined = [], []
    if len(run) >= _MNEMONIC_RUN:
        yield run, joined


def _has_long_run(tokens: list[str]) -> bool:
    """At least 12 consecutive tokens are BIP-39 words."""
    words = bip39_words()
    count = 0
    for token in tokens:
        if token in words:
            count += 1
            if count >= _MNEMONIC_RUN:
                return True
        else:
            count = 0
    return False


def _readings(text: str):
    """(variant, case_split) pairs worth scanning for a phrase.

    The case-split reading is skipped when the variant has no case change
    inside a letter run (both readings are then the same), and a reading is
    skipped when it has no run of 12 wordlist words.
    """
    for variant in _text_variants(text):
        lowered = variant.lower()
        if _has_long_run(_WORD_RE.findall(lowered)):
            yield variant, False
        if _CASE_CHANGE_RE.search(variant) and _has_long_run(
                " ".join(_CASED_WORD_RE.findall(variant)).lower().split()):
            yield variant, True


def has_recovery_phrase(text: str, budget: list[int] | None = None) -> bool:
    """A window of BIP-39 words that reads as a recovery phrase (rule 2 in the module docstring).

    The text is read twice: case-insensitively, and split at case changes as
    well. Every window of 12, 15, 18, 21 or 24 words is checked by
    ``_run_has_phrase``, and every long letter run by ``_concatenated_phrase``.
    ``budget`` holds the number of window starts and checksums the caller may
    still evaluate; each is charged before it is evaluated, and when the
    budget runs out the text is reported as a phrase.
    """
    remaining = budget if budget is not None else [_WINDOW_BUDGET]
    for variant, case_split in _readings(text):
        for run, joined in _phrase_runs(variant, case_split=case_split):
            if _run_has_phrase(run, joined, remaining):
                return True
    return any(_concatenated_phrase(variant) for variant in _text_variants(text))


@lru_cache(maxsize=1)
def _bip39_starts() -> frozenset[str]:
    """The first three letters of every wordlist word (every word has at least three)."""
    return frozenset(word[:3] for word in _bip39_list())


# Words in a no-separator chain that must not be whole case tokens. The first and last
# words of a camelCase stretch can be a suffix or prefix of a token, so two are not enough.
_UNALIGNED_WORDS = 3


def _concatenated_phrase(text: str) -> bool:
    """A letter run holding 12 or more consecutive BIP-39 words with no separator.

    Finds a phrase written with no separator between its words
    (``abandonabilityable...``), in any case, with any letters around it.
    Each run of 36 or more ASCII letters (``_LETTER_RUN_RE``) that is not made
    only of the hex letters a-f (after the ``x`` of a ``0x`` prefix) is read
    once, left to right, trying the six word lengths 3 to 8 at each position.
    A word that is exactly one
    ``_CASED_WORD_RE`` token of the run (``Token`` in ``inputToken``) is a
    case token. ``chains[k][i]`` is the longest chain of words ending at
    letter ``i`` that holds ``k`` words that are not case tokens (``k``
    capped at ``_UNALIGNED_WORDS``); it is 0 where no such chain ends, so a
    chain restarts after letters that are not words. A chain of 12 words
    counts only with at least ``_UNALIGNED_WORDS`` such words: a stretch of
    case tokens is a camelCase or PascalCase run, which the case-split
    reading checks with the checksum, so identifiers such as
    ``inputTokenOutputAmount...`` do not count, while all-lowercase,
    all-uppercase, alternating-case and inner-capital runs do. No checksum is
    used here, and the cost is linear in the text size.
    """
    words, starts = bip39_words(), _bip39_starts()
    top = _UNALIGNED_WORDS
    for match in _LETTER_RUN_RE.finditer(text):
        run = match.group(0)
        letters = run.lower()
        if not _NON_HEX_LETTER_RE.search(letters[1:] if letters[0] == "x" else letters):
            continue  # hex, including the x of a 0x prefix
        token_end = {token.start(): token.end() for token in _CASED_WORD_RE.finditer(run)}
        size = len(letters)
        chains = [bytearray(size + 1) for _ in range(top + 1)]
        for start in range(size - _MIN_WORD + 1):
            if letters[start:start + _MIN_WORD] not in starts:
                continue
            before = [chain[start] for chain in chains]
            for end in range(start + _MIN_WORD, min(start + _MAX_WORD, size) + 1):
                if letters[start:end] not in words:
                    continue
                aligned = token_end.get(start) == end
                for unaligned in range(top + 1):
                    length = before[unaligned]
                    if unaligned and not length:
                        continue  # no chain with this many unaligned words ends at start
                    target = unaligned if aligned else min(unaligned + 1, top)
                    count = min(length + 1, 255)
                    if target == top and count >= _MNEMONIC_RUN:
                        return True
                    if count > chains[target][end]:
                        chains[target][end] = count
    return False


def _run_has_phrase(run: list[str], joined: list[bool], remaining: list[int]) -> bool:
    """A window of ``run`` that counts as a recovery phrase.

    Every window of 12, 15, 18, 21 or 24 words is checked, except an excerpt
    of the wordlist itself (consecutive wordlist entries). A window counts when
    its checksum is valid, or when it is not in alphabetical order and repeats
    no word (12 or 15 words) or at most one (18 to 24 words). A window that
    crosses a join (``joined[i]`` for a word after the first) counts only with
    a valid checksum and at most one repeated word in four.
    """
    index = _bip39_index()
    longest = _MNEMONIC_LENGTHS[-1]
    positions = [index[word] for word in run]
    for start in range(len(positions) - _MNEMONIC_RUN + 1):
        remaining[0] -= 1
        if remaining[0] < 0:
            return True  # budget spent: fail closed
        value, previous, repeats = 0, -1, 0
        ascending = consecutive = True
        crossing = False
        seen: set[int] = set()
        for count, position in enumerate(positions[start:start + longest], 1):
            value = (value << 11) | position
            if position in seen:
                repeats += 1
            seen.add(position)
            ascending = ascending and position > previous
            consecutive = consecutive and (previous < 0 or position == previous + 1)
            crossing = crossing or (count > 1 and joined[start + count - 1])
            previous = position
            if crossing and repeats > longest // 4:
                break  # no longer window from this start can count
            if count not in _MNEMONIC_LENGTH_SET or consecutive:
                continue
            limit = _PLAIN_REPEATS_SHORT if count <= 15 else _PLAIN_REPEATS_LONG
            if not crossing and not ascending and repeats <= limit:
                return True
            if crossing and repeats > count // 4:
                continue
            remaining[0] -= 1
            if remaining[0] < 0 or _checksum_matches(value, count):
                return True
    return False


def _string_leaves(value: Any):
    """String values in a structure, in document order (object keys excluded)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(item))
        elif isinstance(item, str):
            yield item


def phrase_across_values(value: Any, budget: list[int] | None = None) -> bool:
    """A recovery phrase whose words are spread over several string values.

    The values are joined in document order with an underscore between them,
    so a window that spans two values counts only with a valid checksum
    (``has_recovery_phrase``). This finds a phrase passed as a list of words
    or split across fields.
    """
    leaves = list(_string_leaves(value))
    return len(leaves) > 1 and has_recovery_phrase(" _ ".join(leaves), budget)


def find_in_text(text: str) -> str | None:
    """Strict scan of a value that should hold no key material: any secret shape."""
    if _XRPL_SEED_RE.search(text):
        return XRPL_SEED
    if _HEX_KEY_RE.search(text) or next(_decimal_keys(text), None) is not None:
        return EVM_KEY
    if has_mnemonic(text):
        return MNEMONIC
    return None


def _key_value_hit(value: Any) -> str | None:
    """A key-named field holding any secret shape."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return EVM_KEY if _is_int_key(value) else None
    if isinstance(value, str):
        return find_in_text(value)
    if isinstance(value, (dict, list, tuple)):
        return find_in_text(json.dumps(value, default=str))
    return None


def _parse_json_text(text: str) -> Any:
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        return None


def _hash_labelled(text: str, start: int) -> bool:
    """One of the three words before ``start`` labels the value as a hash, and no nearby word names a key.

    Only the ``_LOOKBACK_CHARS`` characters before ``start`` are read, so the
    check costs the same for every match.
    """
    window_start = max(0, start - _LOOKBACK_CHARS)
    words = _NAME_RE.findall(text, window_start, start)
    if window_start and words and _NAME_RE.match(text, window_start - 1) and _NAME_RE.match(text, window_start):
        words = words[1:]  # the first word may be cut off by the window
    if any(_names_a_key(word) for word in words[-_KEY_CONTEXT_SPAN:]):
        return False
    return any(normalize_field(word) in _HASH_WORDS for word in words[-_HASH_CONTEXT_WORDS:])


@lru_cache(maxsize=8192)
def _names_a_key(word: str) -> bool:
    """A word near a value that cancels a hash label: a key word, or a key-named field other than ``key``."""
    norm = normalize_field(word)
    return norm in _KEY_CONTEXT_WORDS or (norm not in KEY_FIELD_NAMES and is_key_field(word))


def _identifier_attributed(text: str, start: int) -> bool:
    """The value at ``start`` follows a quoted field named exactly as a public hash (``"approval_tx": "0x..."``)."""
    match = _ATTRIBUTED_RE.search(text, max(0, start - _ATTRIBUTION_CHARS), start)
    return bool(match) and normalize_field(match.group(1)) in _ATTRIBUTED_HASH_FIELDS


def _free_text_key_hit(text: str, field: str | None) -> str | None:
    """A 64-hex or integer key in a non-key argument string that is not an identifier."""
    if field is not None and _is_identifier_field(field):
        return None
    prose = field is not None and normalize_field(field) in PROSE_FIELD_NAMES
    for match in _HEX_KEY_RE.finditer(text):
        if not prose and len(match.group(0)) + 64 > len(text) and text.strip() == match.group(0):
            continue
        if _hash_labelled(text, match.start()):
            continue
        return EVM_KEY
    for match in _decimal_keys(text):
        if not _hash_labelled(text, match.start()):
            return EVM_KEY
    return None


def _phrase_at(text: str, position: int) -> bool:
    """At least 12 consecutive wordlist words, the first starting at ``position``."""
    words = bip39_words()
    first = _LETTERS_RE.match(text, position)
    if first is None or first.group(0).lower() not in words:
        return False
    count = 0
    for match in _LETTERS_RE.finditer(text, position):
        if match.group(0).lower() not in words:
            return False
        count += 1
        if count == _MNEMONIC_RUN:
            return True
    return False


# The start of a hex key, XRPL seed or decimal integer key (checked for range after matching).
_SECRET_START_RE = re.compile(
    "(?P<hex>" + _HEX_KEY_RE.pattern + ")|(?P<seed>" + _XRPL_SEED_RE.pattern + ")|(?P<digits>"
    + _DECIMAL_KEY_RE.pattern + ")")


_WORDLIST_SHAPED = r"[A-Za-z]{3,8}(?![A-Za-z])"
# A quoted field name whose raw value starts with a possible secret: a hex key, XRPL seed,
# long decimal, or 12 letter runs of wordlist length. The value is a lookahead, so a value
# never hides the field names inside it from later matches.
_SECRET_VALUE_FIELD_RE = re.compile(
    _QUOTED_FIELD_RE.pattern + r"""(?=[\s"'{\[]*(?:""" + _SECRET_START_RE.pattern + "|" + _WORDLIST_SHAPED
    + r"(?:[^A-Za-z]+" + _WORDLIST_SHAPED + r"){11}))")


def _raw_value_hit(text: str, position: int) -> str | None:
    """The raw value at ``position``, past whitespace, quotes and ``{`` or ``[``, is a secret shape."""
    prefix = _VALUE_PREFIX_RE.match(text, position)
    start = prefix.end() if prefix else position
    shape = _SECRET_START_RE.match(text, start)
    if shape is not None:
        if shape.group("hex"):
            return EVM_KEY
        if shape.group("seed"):
            return XRPL_SEED
        if _is_int_key(int(shape.group("digits"))):
            return EVM_KEY
    if _phrase_at(text, start):
        return MNEMONIC
    return None


def _contextual_text_hit(text: str, *, arguments: bool, parsed: bool = False,
                         shapes_checked: bool = False) -> str | None:
    """Text that names a key field (quoted with ``"`` or ``'``).

    Refused when the raw value after the field name, past whitespace, quotes
    and opening ``{`` or ``[``, is a secret shape. Unless ``parsed`` is True,
    it is also refused when a ``0x`` key appears anywhere in it that is
    neither labelled as a hash nor the value of a field named exactly as a
    public hash (``_ATTRIBUTED_HASH_FIELDS``), when it holds an XRPL seed, or
    when it holds a recovery phrase (``has_recovery_phrase``). Argument scans pass
    ``parsed=True`` for JSON text because ``_json_text_hit`` applies its own
    raw-text rules; result scans always apply the text-wide rules.
    ``shapes_checked`` skips the text-wide seed and phrase checks when the
    caller has already applied them to the same text.
    """
    for match in _SECRET_VALUE_FIELD_RE.finditer(text):
        if is_key_field(match.group(1), arguments=arguments):
            hit = _raw_value_hit(text, match.end())
            if hit:
                return hit
    if parsed:
        return None
    named = any(is_key_field(match.group(1), arguments=arguments) for match in _QUOTED_FIELD_RE.finditer(text))
    if not named:
        return None
    for match in _PREFIXED_KEY_RE.finditer(text):
        if not _hash_labelled(text, match.start()) and not _identifier_attributed(text, match.start()):
            return EVM_KEY
    if shapes_checked:
        return None
    if _XRPL_SEED_RE.search(text):
        return XRPL_SEED
    if has_recovery_phrase(text):
        return MNEMONIC
    return None


def _walked_strings(value: Any):
    """Every string and integer value and every object key in a parsed JSON value, as text."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                yield str(key)
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            yield item
        elif isinstance(item, int) and not isinstance(item, bool):
            yield str(item)


def _json_text_hit(text: str, parsed: Any) -> str | None:
    """Raw-text rules for an argument string that parsed as JSON (rule 4 in the module docstring)."""
    hit = _contextual_text_hit(text, arguments=True, parsed=True)
    if hit:
        return hit
    seen: set[str] = set()
    for item in _walked_strings(parsed):
        seen.update(match.group(0) for match in _HEX_KEY_RE.finditer(item))
        seen.update(match.group(0) for match in _DECIMAL_KEY_RE.finditer(item))
    for match in _HEX_KEY_RE.finditer(text):
        if match.group(0) not in seen and not _hash_labelled(text, match.start()):
            return EVM_KEY
    for match in _decimal_keys(text):
        if match.group(0) not in seen and not _hash_labelled(text, match.start()):
            return EVM_KEY
    return None


def find_in_arguments(arguments: Any) -> str | None:
    """Return the secret kind found in MCP tool arguments, or None.

    The rules are in the module docstring. Transaction hashes in hash-named
    fields, as whole field values, or labelled as hashes in text pass.
    """
    budget = [_WINDOW_BUDGET]

    def object_key(key: str) -> str | None:
        if _XRPL_SEED_RE.search(key):
            return XRPL_SEED
        if has_recovery_phrase(key, budget):
            return MNEMONIC
        return _free_text_key_hit(key, "text")

    def walk(value: Any, field: str | None) -> str | None:
        if is_key_field(field, arguments=True):
            hit = _key_value_hit(value)
            if hit:
                return hit
        if isinstance(value, dict):
            for key, item in value.items():
                hit = object_key(str(key)) or walk(item, str(key))
                if hit:
                    return hit
            return None
        if isinstance(value, (list, tuple)):
            for item in value:
                hit = walk(item, field)
                if hit:
                    return hit
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            if _is_int_key(value) and not (field is not None and _is_identifier_field(field)):
                return EVM_KEY
            return None
        if isinstance(value, str):
            if _XRPL_SEED_RE.search(value):
                return XRPL_SEED
            if has_recovery_phrase(value, budget):
                return MNEMONIC
            nested = _parse_json_text(value)
            if nested is not None:
                return walk(nested, None) or _json_text_hit(value, nested)
            return _free_text_key_hit(value, field) or _contextual_text_hit(value, arguments=True,
                                                                             shapes_checked=True)
        return None

    return walk(arguments, None) or (MNEMONIC if phrase_across_values(arguments, budget) else None)


def find_in_result(result: Any) -> str | None:
    """Return the secret kind found in a tool result, or None.

    Only key-named fields count, because results routinely carry transaction
    hashes. JSON carried as text content is parsed and walked, and the raw
    text is then checked with ``_contextual_text_hit`` as well, so a parser
    that drops duplicate keys cannot hide a key-named value.
    """

    def walk(value: Any, field: str | None) -> str | None:
        if is_key_field(field):
            hit = _key_value_hit(value)
            if hit:
                return hit
        if isinstance(value, dict):
            for key, item in value.items():
                hit = walk(item, str(key))
                if hit:
                    return hit
            return None
        if isinstance(value, (list, tuple)):
            for item in value:
                hit = walk(item, None)
                if hit:
                    return hit
            return None
        if isinstance(value, str):
            nested = _parse_json_text(value)
            if nested is not None:
                hit = walk(nested, None)
                if hit:
                    return hit
            return _contextual_text_hit(value, arguments=False)
        return None

    return walk(_jsonable(result), None)


def _argument_texts(value: Any):
    """String leaves, object keys and integers in tool arguments, as text."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                yield str(key)
                stack.append(child)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
        elif isinstance(item, str):
            yield item
        elif isinstance(item, int) and not isinstance(item, bool):
            yield str(item)


def _bare_secret(text: str) -> bool:
    """``text`` alone reads as a secret in free text."""
    return find_in_arguments({"message": text}) is not None


def redact_error(message: str, arguments: Any) -> tuple[str, str | None]:
    """Scan an error message, then remove the argument values it repeats.

    The whole message is scanned before anything is cut or replaced (as free
    text, then as result text); the scan is linear and its window work is
    capped by ``_WINDOW_BUDGET``, so a secret cannot be split into parts the
    scan misses. An argument value that is secret-shaped on its own, such as a
    64-hex digest the caller passed and the argument checks allowed, is an
    echo of the caller's input, so up to ``_ERROR_ECHOES`` such values are
    removed before the scan. Any other argument value, such as one word of a
    recovery phrase, stays in place. When the message holds no secret, its
    first ``_ERROR_CHARS`` characters are returned, with every argument
    string, key or integer of 8 or more characters (the ``_ERROR_VALUES``
    longest) that appears in them replaced with ``[argument value]``. The
    replacement reads a fixed ``_ERROR_CHARS + _ERROR_VALUE_CHARS`` prefix, so
    its cost does not depend on the input size. Returns
    the redacted message and the secret kind found (with an empty message), or
    None when there is none.
    """
    values = sorted({text for text in _argument_texts(arguments) if len(text) >= 8},
                    key=len, reverse=True)[:_ERROR_VALUES]
    echoes = [text for text in values if _bare_secret(text)][:_ERROR_ECHOES]
    scanned = message
    for text in echoes:
        scanned = scanned.replace(text, " ")
    found = find_in_arguments({"message": scanned}) or find_in_result(scanned)
    if found:
        return "", found
    head = message[:_ERROR_CHARS + _ERROR_VALUE_CHARS]
    for text in values:
        if text in head:
            head = head.replace(text, "[argument value]")
    if len(message) > _ERROR_CHARS or len(head) > _ERROR_CHARS:
        head = head[:_ERROR_CHARS] + "..."
    return head, None


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        try:
            return value.model_dump(mode="json")
        except Exception:  # noqa: BLE001 - fall back to the raw object
            return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


# --- Client hook content (strict) --------------------------------------------

HOOK_REDACTED = "[wallet-secret content withheld]"


class HookLimitError(ValueError):
    """Hook content exceeded the depth or node limit of ``scan_hook_content``."""
HOOK_MAX_DEPTH = 32
HOOK_MAX_NODES = 100_000
_HOOK_PUBLIC_HASH_FIELDS = frozenset({
    "txhash", "transactionhash", "blockhash", "sha256", "digest", "contractdigest",
    "codehash", "requesthash",
})
_HOOK_PUBLIC_URL_FIELDS = frozenset({"url", "uri", "refid", "targeturl"})
_HOOK_RPC_URL_FIELDS = frozenset({"url", "uri", "endpoint", "rpcurl", "targeturl"})
_EXPLORER_HOSTS = frozenset({
    "basescan.org", "sepolia.basescan.org", "etherscan.io", "sepolia.etherscan.io",
    "arbiscan.io", "sepolia.arbiscan.io",
})
# The public RPC endpoints the agent's configuration uses.
_RPC_HOSTS = frozenset({"mainnet.base.org", "sepolia.base.org"})
# Never equal to a normalized field name, which holds only [a-z0-9].
_RPC_HASH_PARAM = "<json-rpc transaction hash>"
_TRANSACTION_READ_METHODS = frozenset({"eth_getTransactionByHash", "eth_getTransactionReceipt"})
_PUBLIC_HASH_LINE = re.compile(
    r"(?im)^[ \t]*(?:tx[_ ]?hash|transaction[_ ]?hash|block[_ ]?hash|sha256|digest)[ \t]*[:=][ \t]*"
    r"((?:0[xX])?[a-fA-F0-9]{64})[ \t]*\r?$")


def _exact_https_host(value: str, hosts: frozenset[str]) -> bool:
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and url.hostname in hosts and url.netloc == url.hostname
                and not url.query and not url.fragment)
    except ValueError:
        return False


def public_transaction_url(value: str) -> bool:
    """An exact HTTPS transaction link on an allowlisted explorer host."""
    return (_exact_https_host(value, _EXPLORER_HOSTS)
            and re.fullmatch(r"/tx/0x[a-fA-F0-9]{64}/?", urlsplit(value).path) is not None)


def _rpc_endpoint(value: dict) -> bool:
    """The dict names an allowlisted RPC host in a URL-like field."""
    return any(normalize_field(str(key)) in _HOOK_RPC_URL_FIELDS and isinstance(item, str)
               and _exact_https_host(item, _RPC_HOSTS) and urlsplit(item).path in {"", "/"}
               for key, item in value.items())


def transaction_read_request(value: dict) -> bool:
    """The exact JSON-RPC 2.0 envelope of a single-hash transaction read."""
    params = value.get("params")
    return (value.get("jsonrpc") == "2.0"
            and isinstance(value.get("method"), str) and value["method"] in _TRANSACTION_READ_METHODS
            and set(value) <= {"jsonrpc", "method", "params", "id"}
            and isinstance(params, list) and len(params) == 1 and isinstance(params[0], str)
            and re.fullmatch(r"0x[a-fA-F0-9]{64}", params[0]) is not None)


def _unique_object(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate JSON object key")
    return dict(pairs)


def _decode_json(text: str) -> Any:
    """Parse JSON text, refusing duplicate keys so the parsed and raw views agree."""
    try:
        return json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None


def _skill_version_metadata(value: dict) -> bool:
    """Recognize the server skill document contract, not arbitrary version fields.

    load_skill uses a SHA-256 content fingerprint as its opaque version. Only
    that field gets the public-hash treatment; instructions and resources are
    still scanned, including below secret-named ancestors.
    """
    return (isinstance(value.get("skill"), str) and bool(value["skill"])
            and isinstance(value.get("instructions"), str)
            and all(isinstance(value.get(key), list)
                    and all(isinstance(name, str) for name in value[key])
                    for key in ("required_tools", "optional_tools")))


_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_IMAGE_SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def _image_bytes(data: Any) -> bytes | None:
    """The bytes of strict base64 ``data`` when they begin with a PNG, JPEG, GIF or WebP signature."""
    if not isinstance(data, str) or not data:
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    head = raw[:12]
    if head.startswith(_IMAGE_SIGNATURES) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return raw
    return None


def _image_block(block: Any, *, listed: bool) -> tuple[str | None, str, bytes] | None:
    """(parent field or None, data field, image bytes) of an image block a host renders, or None.

    A top-level block (``listed`` False) counts in the Claude Code ``Read``
    shape; a block in a content list counts in the Messages API or MCP shape.
    """
    if not isinstance(block, dict) or block.get("type") != "image":
        return None
    file, source = block.get("file"), block.get("source")
    if not listed and isinstance(file, dict) and file.get("type") in _IMAGE_MEDIA_TYPES:
        parent, holder, key = "file", file, "base64"  # Claude Code Read result
    elif (listed and isinstance(source, dict) and source.get("type") == "base64"
          and source.get("media_type") in _IMAGE_MEDIA_TYPES):
        parent, holder, key = "source", source, "data"  # Messages API image block
    elif listed and block.get("mimeType") in _IMAGE_MEDIA_TYPES:
        parent, holder, key = None, block, "data"  # MCP image content
    else:
        return None
    raw = _image_bytes(holder.get(key))
    return None if raw is None else (parent, key, raw)


def scan_image_blocks(value: Any) -> tuple[Any, bool]:
    """Read the image blocks of tool output as bytes rather than as base64 text.

    Returns the output with each qualifying block's base64 replaced by
    ``HOOK_REDACTED`` (``value`` itself when no block qualifies; ``value`` is
    never modified), and whether any image's bytes, read as Latin-1 text, hold
    a secret shape. The module docstring, "Image bytes in tool output", lists
    the qualifying blocks.
    """
    found = False

    def replaced(block: Any, listed: bool) -> Any:
        nonlocal found
        image = _image_block(block, listed=listed)
        if image is None:
            return block
        parent, key, raw = image
        found = found or _hook_text_hit(raw.decode("latin-1"), [_WINDOW_BUDGET])
        if parent is None:
            return {**block, key: HOOK_REDACTED}
        return {**block, parent: {**block[parent], key: HOOK_REDACTED}}

    def replaced_list(blocks: list) -> list:
        result = [replaced(block, True) for block in blocks]
        return result if any(new is not old for new, old in zip(result, blocks)) else blocks

    if isinstance(value, list):
        clean = replaced_list(value)
    elif isinstance(value, dict) and isinstance(value.get("content"), list):
        content = replaced_list(value["content"])
        clean = value if content is value["content"] else {**value, "content": content}
    else:
        clean = replaced(value, False)
    return clean, found


def scan_hook_content(value: Any, *, output: bool, structured: bool = False) -> tuple[Any, bool]:
    """Strict scan of client hook content; returns (shape-preserving redaction, found).

    ``output`` is True for tool output and errors, which allows labelled hash
    lines. ``structured`` is True for an MCP tool result, which also allows
    whole-value public-hash fields; shell and file output never get that
    exemption. A JSON-RPC transaction read is exempt only below a dict that
    names an allowlisted RPC host. A string that parses as JSON is scanned
    both parsed and as raw text with exempted values removed, so a parser
    difference fails closed. Raises ``HookLimitError`` past the depth or node limit.
    """
    nodes = 0
    budget = [_WINDOW_BUDGET]

    def text_hit(text: str, secret: bool) -> bool:
        if secret:
            return find_in_text(text) is not None
        return _hook_text_hit(text, budget)

    def scan(item: Any, secret: bool, field: str, depth: int, rpc_ok: bool,
             exempt: list[str]) -> tuple[Any, bool]:
        nonlocal nodes
        nodes += 1
        if depth > HOOK_MAX_DEPTH or nodes > HOOK_MAX_NODES:
            raise HookLimitError("Detector traversal limit")
        if isinstance(item, dict):
            result, hit = {}, False
            endpoint = not secret and _rpc_endpoint(item)
            rpc_read = (rpc_ok or endpoint) and not secret and transaction_read_request(item)
            skill_metadata = output and structured and not secret and _skill_version_metadata(item)
            for key, child in item.items():
                clean_key, key_hit = scan(str(key), False, "", depth + 1, False, exempt)
                name = normalize_field(str(key))
                child_field = _RPC_HASH_PARAM if rpc_read and key == "params" else name
                if skill_metadata and key == "version":
                    child_field = "sha256"
                # Only the endpoint dictionary's own field values may hold the request.
                clean, found = scan(child, secret or is_key_field(str(key), arguments=True),
                                    child_field, depth + 1, endpoint, exempt)
                result[clean_key] = clean
                hit = hit or found or key_hit
            return result, hit
        if isinstance(item, (list, tuple)):
            result_list, hit = [], False
            for child in item:
                # A batch list passes the exemption to its request dictionaries, not to nested lists.
                clean, found = scan(child, secret, field, depth + 1,
                                    rpc_ok and isinstance(child, (dict, str)), exempt)
                result_list.append(clean)
                hit = hit or found
            return result_list, hit
        if isinstance(item, bool) or item is None:
            return item, False
        if isinstance(item, (int, float)):
            return (HOOK_REDACTED, True) if text_hit(str(item), secret) else (item, False)
        if not isinstance(item, str):
            return item, False
        decoded = _decode_json(item)
        if isinstance(decoded, (dict, list, str)) and decoded != item:
            nested_exempt: list[str] = []
            clean, hit = scan(decoded, secret, field, depth + 1, rpc_ok, nested_exempt)
            if not hit:
                raw = item
                for value_text in nested_exempt:
                    raw = raw.replace(json.dumps(value_text)[1:-1], " ")
                hit = text_hit(raw, secret)
                clean = HOOK_REDACTED if hit else clean
            if hit:
                return (json.dumps(clean, ensure_ascii=True) if clean != HOOK_REDACTED else clean), True
            exempt.extend(nested_exempt)
            return item, False
        candidate = item
        if not secret:
            if field == _RPC_HASH_PARAM and re.fullmatch(r"0x[a-fA-F0-9]{64}", item):
                exempt.append(item)
                return item, False
            if field in _HOOK_PUBLIC_URL_FIELDS and public_transaction_url(item):
                exempt.append(item)
                return item, False
            if structured and field in _HOOK_PUBLIC_HASH_FIELDS and _HEX_KEY_RE.fullmatch(item.strip()):
                exempt.append(item)
                return item, False
            if output:
                candidate = _PUBLIC_HASH_LINE.sub("[public hash]", candidate)
                if candidate != item:
                    exempt.append(item)
        if text_hit(candidate, secret):
            return HOOK_REDACTED, True
        return item, False

    clean, hit = scan(value, False, "", 0, False, [])
    if not hit and phrase_across_values(value, budget):
        return _redact_strings(value), True
    return clean, hit


def _redact_strings(value: Any) -> Any:
    """``value`` with every string replaced by ``HOOK_REDACTED``, keeping its shape."""
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    return HOOK_REDACTED if isinstance(value, str) else value


def _hook_text_hit(text: str, budget: list[int]) -> bool:
    """Any 64-hex value, integer key or XRPL seed, or a recovery phrase (``has_recovery_phrase``)."""
    return bool(_XRPL_SEED_RE.search(text) or _HEX_KEY_RE.search(text)
                or next(_decimal_keys(text), None) is not None or has_recovery_phrase(text, budget))


_JSON_ESCAPE_RE = re.compile(r"\\(?:u[0-9a-fA-F]{4}|.)", re.DOTALL)


def hook_raw_text_hit(text: str) -> bool:
    """Linear scan of serialized hook content that is too large or deep to walk.

    The text is read twice: as it is, and with JSON escapes read as spaces so
    a phrase split by an escaped newline still reads as words. Reading it as
    it is keeps a value that follows a literal backslash (``C:\\wallets\\<key>``)
    whole. True when either reading holds any 64-hex value, integer key, XRPL
    seed or recovery phrase, or a key-named field whose raw value is a secret
    shape.
    """
    readings = [text]
    unescaped = _JSON_ESCAPE_RE.sub(" ", text)
    if unescaped != text:
        readings.append(unescaped)
    budget = [_WINDOW_BUDGET]
    for reading in readings:
        if _hook_text_hit(reading, budget):
            return True
        if _contextual_text_hit(reading, arguments=True, parsed=True) is not None:
            return True
    return False
