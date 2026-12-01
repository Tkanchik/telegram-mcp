import itertools
import re
from collections import Counter
from datetime import datetime
from statistics import median

_WORD_RE = re.compile(r"\w+", re.UNICODE)
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]",
    re.UNICODE,
)
_PAREN_SMILE_RE = re.compile(r"(?:\){2,}|\({2,}|(?<!\()\)\s*$)")
_PROFANITY_RE = re.compile(
    r"\b(?:"
    r"бля(?:ть|дь|д\w*|т\w*)?|"
    r"(?:на|за|по|про|у|до|вы|пере|при|отъ|съ|въ|разъ|подъ)?(?:еб(?:а|л|н|у|ы)\w*|ёб\w*)|"
    r"долб[ао][её]б\w*|"
    r"(?:на|по|о|а|ни)?ху(?:й\w*|[еёяю]\w*)|"
    r"(?:с|рас|до|при|от|за)?пизд\w*|"
    r"сук[аи]|сучк\w*|"
    r"муда[кч]\w*|мудил\w*|"
    r"пид(?:ор|р|ар)\w*|"
    r"(?:на|по|ни)?хер(?:а|н\w*)?|"
    r"(?:на|по|ни)?хрен\w*|"
    r"залуп\w*|г[ао]ндон\w*|"
    r"fuck\w*|shit\w*|bitch\w*|blyat|blyad|pizdec|eblan|dolbaeb"
    r")\b",
    re.IGNORECASE | re.UNICODE,
)
_POLITENESS_RE = re.compile(
    r"\b(?:спасибо|спс|пожалуйста|пж|извини(?:те)?|прости(?:те)?|благодарю|здравствуйте|добрый\s+(?:день|вечер|утро))\b",
    re.IGNORECASE | re.UNICODE,
)
_STICKER_TYPES = {"sticker", "messagesticker"}
_VOICE_TYPES = {"voice", "voicenote", "video_note", "videonote", "messagevoicenote", "messagevideonote"}


def _parse_ts(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _sort_key(msg: dict, index: int) -> tuple[int, float, int, int]:
    ts = _parse_ts(msg.get("timestamp"))
    mid = msg.get("message_id")
    mid_int = int(mid) if isinstance(mid, str) and mid.isdigit() else 0
    return (0 if ts is not None else 1, ts if ts is not None else 0.0, mid_int, index)


def _round(value: float, digits: int = 3) -> float:
    return round(float(value), digits)


def _percentile(sorted_vals: list[int], pct: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, round((len(sorted_vals) - 1) * pct)))
    return sorted_vals[idx]


def _format_sample_item(msg: dict) -> str:
    text = (msg.get("text") or "").strip()
    if text:
        return text if len(text) <= 120 else text[:117].rstrip() + "..."
    ctype = str(msg.get("content_type") or "media").lower()
    if ctype in _STICKER_TYPES:
        emoji = ""
        attachments = msg.get("attachments") or []
        if attachments and isinstance(attachments[0], dict):
            emoji = str(attachments[0].get("emoji") or "")
        return f"[sticker {emoji}]".strip() if emoji else "[sticker]"
    return f"[{ctype}]"


def _build_guidance(
    *,
    sufficient_data: bool,
    multi_ratio: float,
    avg_per_turn: float,
    split_opener_ratio: float,
    median_pause: float | None,
    median_chars: float,
    short_ratio: float,
    lowercase_ratio: float | None,
    trailing_period_ratio: float,
    question_ratio: float,
    emoji_ratio: float,
    paren_smile_ratio: float,
    sticker_ratio: float,
    profanity_ratio: float,
    politeness_ratio: float,
) -> list[str]:
    if not sufficient_data:
        return ["Not enough human outgoing messages in this chat yet; rely on visible history cautiously."]
    hints: list[str] = []
    if multi_ratio >= 0.4:
        pause_note = f" with ~{round(median_pause)}s gaps" if median_pause is not None else ""
        hints.append(
            f"Often sends multi-message bursts ({round(multi_ratio * 100)}% of turns, "
            f"avg {avg_per_turn:.1f} msgs/turn{pause_note}); split replies into short consecutive messages."
        )
    elif multi_ratio <= 0.15:
        hints.append(
            f"Usually replies in a single message ({round((1 - multi_ratio) * 100)}% of turns); "
            "avoid artificially splitting simple answers."
        )
    else:
        hints.append(
            f"Mixes single replies and short bursts ({round(multi_ratio * 100)}% multi-message turns, "
            f"avg {avg_per_turn:.1f} msgs/turn)."
        )

    if split_opener_ratio >= 0.35 and multi_ratio >= 0.25:
        hints.append(
            f"Frequently starts a burst with a 1–2 word opener ({round(split_opener_ratio * 100)}% of bursts) "
            "before sending the follow-up message."
        )

    if short_ratio >= 0.45 or median_chars <= 25:
        hints.append(
            f"Writes very concise messages (median {round(median_chars)} chars, "
            f"{round(short_ratio * 100)}% are 1–2 words)."
        )
    elif median_chars >= 110:
        hints.append(f"Tends to write longer messages (median {round(median_chars)} chars).")

    if lowercase_ratio is not None:
        if lowercase_ratio >= 0.65:
            hints.append(f"Mostly starts messages in lowercase ({round(lowercase_ratio * 100)}%).")
        elif lowercase_ratio <= 0.2:
            hints.append(f"Usually capitalizes message openings ({round((1 - lowercase_ratio) * 100)}%).")

    if trailing_period_ratio <= 0.12:
        hints.append("Rarely puts trailing periods at the end of messages.")
    elif trailing_period_ratio >= 0.55:
        hints.append(f"Often ends messages with a period ({round(trailing_period_ratio * 100)}%).")

    if paren_smile_ratio >= 0.12:
        hints.append(f"Uses text parenthesis smiles like ')' / '))' ({round(paren_smile_ratio * 100)}% of text messages).")
    if emoji_ratio >= 0.2:
        hints.append(f"Uses Unicode emojis regularly ({round(emoji_ratio * 100)}% of text messages).")
    elif emoji_ratio <= 0.03 and paren_smile_ratio < 0.05:
        hints.append("Almost never uses emojis in this chat.")

    if sticker_ratio >= 0.08:
        hints.append(f"Sends stickers occasionally ({round(sticker_ratio * 100)}% of outgoing messages).")
    if profanity_ratio >= 0.05:
        hints.append(
            f"Uses casual profanity naturally in this chat ({round(profanity_ratio * 100)}% of text messages); "
            "match the same informal register without sanitizing."
        )
    elif profanity_ratio == 0.0:
        hints.append("Avoids profanity in this chat; keep wording clean.")
    if politeness_ratio <= 0.05:
        hints.append(
            f"Rarely uses formal politeness markers like 'спасибо'/'пожалуйста' ({round(politeness_ratio * 100)}%); "
            "avoid out-of-character polite sign-offs or calling the peer by formal name unless seen in history."
        )
    if question_ratio <= 0.15:
        hints.append(f"Asks questions sparingly ({round(question_ratio * 100)}% of text messages contain '?').")
    return hints


def analyze_sending_style(
    messages: list[dict],
    *,
    burst_gap_seconds: float = 45.0,
    include_mcp_messages: bool = False,
) -> dict:
    ordered = [msg for _, msg in sorted(enumerate(messages), key=lambda pair: _sort_key(pair[1], pair[0]))]

    excluded_mcp = 0
    turns: list[list[dict]] = []
    current_turn: list[dict] = []
    last_ts: float | None = None

    for msg in ordered:
        outgoing = bool(msg.get("outgoing"))
        sent_by_mcp = bool(msg.get("sent_by_mcp"))
        if not outgoing:
            if current_turn:
                turns.append(current_turn)
                current_turn = []
                last_ts = None
            continue
        if sent_by_mcp and not include_mcp_messages:
            excluded_mcp += 1
            if current_turn:
                turns.append(current_turn)
                current_turn = []
                last_ts = None
            continue

        ts = _parse_ts(msg.get("timestamp"))
        if current_turn and last_ts is not None and ts is not None and (ts - last_ts) > burst_gap_seconds:
            turns.append(current_turn)
            current_turn = []
        current_turn.append(msg)
        if ts is not None:
            last_ts = ts

    if current_turn:
        turns.append(current_turn)

    user_messages = [msg for turn in turns for msg in turn]
    total_user = len(user_messages)
    if total_user == 0:
        return {
            "scanned_messages": len(ordered),
            "user_messages_analyzed": 0,
            "text_messages_analyzed": 0,
            "excluded_mcp_messages": excluded_mcp,
            "sufficient_data": False,
            "burst_gap_seconds": burst_gap_seconds,
            "bursts": {
                "turn_count": 0,
                "multi_message_turn_ratio": 0.0,
                "avg_messages_per_turn": 0.0,
                "median_messages_per_turn": 0.0,
                "max_messages_in_turn": 0,
                "burst_size_distribution": {"1": 0, "2": 0, "3": 0, "4+": 0},
                "split_short_opener_ratio": 0.0,
                "intra_burst_pause_seconds": None,
            },
            "message_shape": {
                "char_length": None,
                "word_count": None,
                "short_message_ratio": 0.0,
                "multiline_ratio": 0.0,
                "short_reply_examples": [],
            },
            "formatting": {
                "lowercase_start_ratio": None,
                "trailing_period_ratio": 0.0,
                "ellipsis_ratio": 0.0,
                "question_ratio": 0.0,
                "exclamation_ratio": 0.0,
                "parenthesis_smile_ratio": 0.0,
                "emoji_message_ratio": 0.0,
                "profanity_ratio": 0.0,
                "politeness_ratio": 0.0,
                "reply_usage_ratio": 0.0,
            },
            "media_mix": {
                "sticker_ratio": 0.0,
                "voice_ratio": 0.0,
                "non_text_ratio": 0.0,
            },
            "sample_bursts": [],
            "guidance": ["No human outgoing messages found in the scanned history window."],
        }

    turn_sizes = [len(t) for t in turns]
    multi_turns = [t for t in turns if len(t) >= 2]
    dist = {"1": 0, "2": 0, "3": 0, "4+": 0}
    for size in turn_sizes:
        if size == 1:
            dist["1"] += 1
        elif size == 2:
            dist["2"] += 1
        elif size == 3:
            dist["3"] += 1
        else:
            dist["4+"] += 1

    intra_pauses: list[float] = []
    short_openers = 0
    for turn in multi_turns:
        first_text = (turn[0].get("text") or "").strip()
        first_words = _WORD_RE.findall(first_text)
        if first_text and (1 <= len(first_words) <= 2 or len(first_text) <= 15):
            short_openers += 1
        for prev, curr in itertools.pairwise(turn):
            t1, t2 = _parse_ts(prev.get("timestamp")), _parse_ts(curr.get("timestamp"))
            if t1 is not None and t2 is not None and t2 >= t1:
                intra_pauses.append(t2 - t1)

    pause_stats = None
    if intra_pauses:
        pause_stats = {
            "median": _round(median(intra_pauses), 2),
            "avg": _round(sum(intra_pauses) / len(intra_pauses), 2),
            "min": _round(min(intra_pauses), 2),
            "max": _round(max(intra_pauses), 2),
        }

    texts = [(msg.get("text") or "").strip() for msg in user_messages]
    non_empty_texts = [t for t in texts if t]
    n_text = len(non_empty_texts)

    char_lengths = sorted(len(t) for t in non_empty_texts)
    word_counts = sorted(len(_WORD_RE.findall(t)) for t in non_empty_texts)

    short_counter: Counter[str] = Counter()
    short_display: dict[str, str] = {}
    short_msg_count = 0
    multiline_count = 0
    alpha_starts = 0
    lowercase_starts = 0
    trailing_period_count = 0
    ellipsis_count = 0
    question_count = 0
    exclamation_count = 0
    paren_smile_count = 0
    emoji_count = 0
    profanity_count = 0
    politeness_count = 0

    for text in non_empty_texts:
        words = _WORD_RE.findall(text)
        if 1 <= len(words) <= 2 and len(text) <= 32:
            short_msg_count += 1
            key = text.lower()
            short_counter[key] += 1
            short_display.setdefault(key, text)
        elif len(words) == 0 and len(text) <= 10:
            short_msg_count += 1
        if "\n" in text:
            multiline_count += 1
        first_char = text[0]
        if first_char.isalpha():
            alpha_starts += 1
            if first_char.islower():
                lowercase_starts += 1
        if text.endswith(".") and not text.endswith(".."):
            trailing_period_count += 1
        if "..." in text or "…" in text:
            ellipsis_count += 1
        if "?" in text:
            question_count += 1
        if "!" in text:
            exclamation_count += 1
        if _PAREN_SMILE_RE.search(text):
            paren_smile_count += 1
        if _EMOJI_RE.search(text):
            emoji_count += 1
        if _PROFANITY_RE.search(text):
            profanity_count += 1
        if _POLITENESS_RE.search(text):
            politeness_count += 1

    reply_count = sum(1 for m in user_messages if m.get("reply_to_message_id"))
    sticker_count = sum(1 for m in user_messages if str(m.get("content_type") or "").lower() in _STICKER_TYPES)
    voice_count = sum(1 for m in user_messages if str(m.get("content_type") or "").lower() in _VOICE_TYPES)
    non_text_count = sum(1 for m in user_messages if not (m.get("text") or "").strip())

    multi_ratio = len(multi_turns) / len(turns)
    avg_per_turn = total_user / len(turns)
    split_opener_ratio = short_openers / len(multi_turns) if multi_turns else 0.0
    short_ratio = short_msg_count / n_text if n_text else 0.0
    lowercase_ratio = (lowercase_starts / alpha_starts) if alpha_starts else None
    trailing_period_ratio = trailing_period_count / n_text if n_text else 0.0
    question_ratio = question_count / n_text if n_text else 0.0
    emoji_ratio = emoji_count / n_text if n_text else 0.0
    paren_smile_ratio = paren_smile_count / n_text if n_text else 0.0
    profanity_ratio = profanity_count / n_text if n_text else 0.0
    politeness_ratio = politeness_count / n_text if n_text else 0.0
    sticker_ratio = sticker_count / total_user
    sufficient = total_user >= 5

    sample_bursts = [[_format_sample_item(m) for m in turn[:6]] for turn in multi_turns[-5:]]
    short_examples = [short_display[k] for k, _ in short_counter.most_common(8)]

    char_stats = None
    word_stats = None
    if n_text:
        char_stats = {
            "avg": _round(sum(char_lengths) / n_text, 1),
            "median": _round(median(char_lengths), 1),
            "p90": _percentile(char_lengths, 0.9),
            "min": char_lengths[0],
            "max": char_lengths[-1],
        }
        word_stats = {
            "avg": _round(sum(word_counts) / n_text, 1),
            "median": _round(median(word_counts), 1),
        }

    guidance = _build_guidance(
        sufficient_data=sufficient,
        multi_ratio=multi_ratio,
        avg_per_turn=avg_per_turn,
        split_opener_ratio=split_opener_ratio,
        median_pause=pause_stats["median"] if pause_stats else None,
        median_chars=char_stats["median"] if char_stats else 0.0,
        short_ratio=short_ratio,
        lowercase_ratio=lowercase_ratio,
        trailing_period_ratio=trailing_period_ratio,
        question_ratio=question_ratio,
        emoji_ratio=emoji_ratio,
        paren_smile_ratio=paren_smile_ratio,
        sticker_ratio=sticker_ratio,
        profanity_ratio=profanity_ratio,
        politeness_ratio=politeness_ratio,
    )

    return {
        "scanned_messages": len(ordered),
        "user_messages_analyzed": total_user,
        "text_messages_analyzed": n_text,
        "excluded_mcp_messages": excluded_mcp,
        "sufficient_data": sufficient,
        "burst_gap_seconds": burst_gap_seconds,
        "bursts": {
            "turn_count": len(turns),
            "multi_message_turn_ratio": _round(multi_ratio),
            "avg_messages_per_turn": _round(avg_per_turn, 2),
            "median_messages_per_turn": _round(median(turn_sizes), 2),
            "max_messages_in_turn": max(turn_sizes),
            "burst_size_distribution": dist,
            "split_short_opener_ratio": _round(split_opener_ratio),
            "intra_burst_pause_seconds": pause_stats,
        },
        "message_shape": {
            "char_length": char_stats,
            "word_count": word_stats,
            "short_message_ratio": _round(short_ratio),
            "multiline_ratio": _round(multiline_count / n_text) if n_text else 0.0,
            "short_reply_examples": short_examples,
        },
        "formatting": {
            "lowercase_start_ratio": _round(lowercase_ratio) if lowercase_ratio is not None else None,
            "trailing_period_ratio": _round(trailing_period_ratio),
            "ellipsis_ratio": _round(ellipsis_count / n_text) if n_text else 0.0,
            "question_ratio": _round(question_ratio),
            "exclamation_ratio": _round(exclamation_count / n_text) if n_text else 0.0,
            "parenthesis_smile_ratio": _round(paren_smile_ratio),
            "emoji_message_ratio": _round(emoji_ratio),
            "profanity_ratio": _round(profanity_ratio),
            "politeness_ratio": _round(politeness_ratio),
            "reply_usage_ratio": _round(reply_count / total_user),
        },
        "media_mix": {
            "sticker_ratio": _round(sticker_ratio),
            "voice_ratio": _round(voice_count / total_user),
            "non_text_ratio": _round(non_text_count / total_user),
        },
        "sample_bursts": sample_bursts,
        "guidance": guidance,
    }
