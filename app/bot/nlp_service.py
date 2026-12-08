from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal

from app.services.invoice_pricing import resolve_unit_price


@dataclass
class ParseResult:
    intent: str
    entities: dict[str, object]
    confidence: float = 0.9


class NLPService:
    """
    Natural language processing for invoice commands.

    Single Responsibility: Parse text into structured invoice data.
    """

    AMOUNT_PATTERN = re.compile(r"(?:₦|ngn)?\s?([0-9]{3,}(?:,[0-9]{3})*|[0-9]+)(?:\.[0-9]{1,2})?")
    # Detect USD-prefixed amounts: $50, $1,200.50, USD 500, usd500
    USD_AMOUNT_PATTERN = re.compile(r"(?:\$|usd)\s?([0-9]{1,}(?:,[0-9]{3})*|[0-9]+)(?:\.[0-9]{1,2})?", re.IGNORECASE)

    # Phone number patterns - supports Nigerian and international formats
    # Nigerian: +2348012345678, 2348012345678, 08012345678, 8012345678
    # International: +1234567890, +447123456789, +33612345678, etc.
    NIGERIAN_PHONE_PATTERN = re.compile(r"(\+?234[7-9]\d{9}|\+?[7-9]\d{9}|0[7-9]\d{9})")
    INTL_PHONE_PATTERN = re.compile(r"(\+[1-9]\d{6,14})")
    # Combined pattern for extraction - Nigerian first (more specific), then international
    PHONE_PATTERN = re.compile(r"(\+?234[7-9]\d{9}|0[7-9]\d{9}|[7-9]\d{9}|\+[1-9]\d{6,14})")

    # Email pattern
    # Matches: user@example.com, name.surname@company.co.uk
    EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")

    # Filler words to remove from speech transcripts
    FILLER_WORDS = ["uhh", "umm", "like", "you know", "so", "basically", "actually"]

    # Common spoken number patterns (Nigerian English)
    NUMBER_WORDS = {
        r"\bfifty thousand\b": "50000",
        r"\bone hundred thousand\b": "100000",
        r"\btwo hundred thousand\b": "200000",
        r"\btwenty[- ]?five thousand\b": "25000",
        r"\bthirty thousand\b": "30000",
        r"\bforty thousand\b": "40000",
        r"\bsixty thousand\b": "60000",
        r"\bseventy thousand\b": "70000",
        r"\beighty thousand\b": "80000",
        r"\bninety thousand\b": "90000",
        r"\bone million\b": "1000000",
        r"\btwo million\b": "2000000",
        r"\bfive hundred\b": "500",
        r"\bone thousand\b": "1000",
        r"\bfive thousand\b": "5000",
        r"\bten thousand\b": "10000",
    }

    DIGIT_WORDS = {
        "zero": "0",
        "oh": "0",
        "o": "0",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
    }

    # Common Nigerian names for smarter extraction
    COMMON_NAMES = {
        "joy",
        "ada",
        "mike",
        "john",
        "mary",
        "grace",
        "blessing",
        "favour",
        "chidi",
        "emeka",
        "ngozi",
        "chioma",
        "uche",
        "eze",
        "amara",
        "kemi",
        "tunde",
        "segun",
        "bola",
        "funke",
        "yemi",
        "femi",
        "bukky",
        "tobi",
        "dayo",
        "kunle",
        "sade",
        "wale",
        "ayo",
        "ola",
        "tola",
        "shade",
        "monica",
        "peter",
        "paul",
        "james",
        "david",
        "sarah",
        "ruth",
        "esther",
        "fatimah",
        "fatima",
        "aisha",
        "musa",
        "ibrahim",
        "yusuf",
        "abdullahi",
        "solomon",
        "daniel",
        "samuel",
        "joshua",
        "rachel",
        "rebecca",
        "hannah",
    }

    def parse_text(
        self,
        text: str,
        is_speech: bool = False,
        caller_currency: str = "NGN",
    ) -> ParseResult:
        """
        Parse text command into structured data.

        Args:
            text: User input text
            is_speech: Whether text is from speech transcription
            caller_currency: The caller's preferred currency (e.g. "NGN" or "USD").
                When "USD", small amounts (1+ digit) are accepted automatically
                without requiring $ or "usd" markers in the message.

        Returns:
            ParseResult with intent and extracted entities
        """
        # Clean speech artifacts if needed
        if is_speech:
            text = self._clean_speech_text(text)

        lower = text.lower().strip()
        lower = re.sub(r"\b(?:inovice|invioce|invoce)\b", "invoice", lower)
        command = re.match(
            r"^(?:(?:please|pls|abeg|oya|help me|can you|could you|would you|i wan(?:t)?(?: to)?)\s+)*"
            r"(?:(?:create|make|prepare|send|raise|generate|do)\s+(?:an?\s+)?(?:invoice|bill)|"
            r"invoice|bill|charge)\b",
            lower,
        )
        if command and not self._is_question(lower.rstrip("?")):
            lower = "invoice " + re.sub(r"^(?:for|to)\s+", "", lower[command.end() :].strip())
            entities = self._extract_invoice(lower, caller_currency=caller_currency)
            confidence = 0.45 if entities.get("clarification") else 0.95
            if not entities.get("clarification") and (
                entities["customer_name"] == "Customer"
                or any(line["unit_price"] is None for line in entities["lines"])
                or any(line["description"] == "Item" for line in entities["lines"])
            ):
                confidence = 0.65
            return ParseResult(intent="create_invoice", entities=entities, confidence=confidence)
        return ParseResult(intent="unknown", entities={}, confidence=0.2)

    @staticmethod
    def _is_question(text: str) -> bool:
        """Return True if *text* is a question about invoices, not an invoice command.

        Catches patterns like:
            "Can I create invoice in dollar?"
            "How do I invoice someone?"
            "What is an invoice?"
        """
        # Starts with a question word
        question_starters = (
            "can i",
            "can we",
            "how do",
            "how to",
            "how can",
            "what is",
            "what's",
            "what are",
            "is it",
            "is there",
            "do you",
            "does it",
            "could i",
            "will it",
            "would it",
            "why",
            "where",
            "when",
        )
        stripped = text.strip().rstrip("?")
        if any(stripped.startswith(q) for q in question_starters):
            return True
        # Ends with "?" and doesn't start with "invoice" (an actual command)
        if text.strip().endswith("?") and not stripped.startswith("invoice"):
            return True
        return False

    def _clean_speech_text(self, text: str) -> str:
        """
        Clean speech transcription artifacts.

        Removes filler words and converts number words to digits.
        DRY: Single place for all speech cleaning logic.
        """
        # Remove filler words
        for filler in self.FILLER_WORDS:
            text = re.sub(rf"\b{filler}\b", "", text, flags=re.IGNORECASE)

        # Convert spoken numbers to digits
        for pattern, number in self.NUMBER_WORDS.items():
            text = re.sub(pattern, number, text, flags=re.IGNORECASE)
        text = re.sub(
            r"\b(" + "|".join(self._QUANTITY_WORDS) + r")\s+thousand\b",
            lambda m: str(int(self._QUANTITY_WORDS[m.group(1).lower()]) * 1000),
            text,
            flags=re.IGNORECASE,
        )

        # Normalize whitespace
        text = re.sub(r"\s+", " ", text).strip()

        # Convert sequences of digit words (e.g. "zero eight") into numeric strings
        tokens = []
        digit_buffer: list[str] = []
        for raw_token in text.split():
            token_lower = raw_token.lower().rstrip(",;:.!?")
            if token_lower in self.DIGIT_WORDS:
                digit_buffer.append(self.DIGIT_WORDS[token_lower])
                punctuation = raw_token[len(token_lower) :]
                if punctuation:
                    tokens.append("".join(digit_buffer) + punctuation)
                    digit_buffer = []
                continue
            if digit_buffer:
                tokens.append("".join(digit_buffer))
                digit_buffer = []
            tokens.append(raw_token)
        if digit_buffer:
            tokens.append("".join(digit_buffer))

        text = " ".join(tokens)

        return text

    def _extract_phone(self, text: str) -> str | None:
        """
        Extract phone number from text - supports Nigerian and international formats.

        Returns normalized phone number with + prefix or None if not found.

        Handles:
            - Spaces in phone numbers: "0902018 0595" → "+2349020180595"
            - Standard formats: "08012345678" → "+2348012345678"
            - With country code: "2348012345678" → "+2348012345678"

        Nigerian Examples:
            "+2348012345678" → "+2348012345678"
            "2348012345678"  → "+2348012345678"
            "08012345678"    → "+2348012345678"
            "8012345678"     → "+2348012345678"
            "0902018 0595"   → "+2349020180595"

        International Examples:
            "+14155551234"   → "+14155551234" (US)
            "+447911123456"  → "+447911123456" (UK)
            "+33612345678"   → "+33612345678" (France)
        """
        match = self._phone_match(text)
        if not match:
            return None
        phone = re.sub(r"[ -]", "", match.group())

        # If already has +, it's properly formatted
        if phone.startswith("+"):
            return phone

        # Check if it's a Nigerian number format
        if phone.startswith("234") and len(phone) == 13:
            return "+" + phone
        elif phone.startswith("0") and len(phone) == 11 and phone[1] in "789":
            return "+234" + phone[1:]  # Remove leading 0, add +234
        elif len(phone) == 10 and phone[0] in "789":
            return "+234" + phone  # Add +234 country code

        # For other international formats without +, return as-is with + prefix
        # This handles cases like "14155551234" → "+14155551234"
        return "+" + phone

    def _extract_name_from_text(self, text: str) -> str:
        """
        Extract customer name from text when format is non-standard.

        Handles cases like 'Invoice 500, Monica fish' where amount comes before name.
        Looks for known names or capitalized words that aren't amounts/items.

        Returns:
            Extracted name or 'Customer' as fallback.
        """
        # Remove 'invoice' prefix and split
        clean = re.sub(r"^invoice\s+", "", text.lower())
        tokens = clean.replace(",", " ").split()

        # First pass: look for known common names
        for token in tokens:
            if token in self.COMMON_NAMES:
                return token.capitalize()

        # Second pass: find first alphabetic token that's not a common item word
        item_words = {
            "wig",
            "hair",
            "braids",
            "gel",
            "shoe",
            "shoes",
            "shirt",
            "dress",
            "bag",
            "phone",
            "laptop",
            "service",
            "consulting",
            "design",
            "food",
            "fish",
            "rice",
            "item",
            "product",
            "goods",
            "delivery",
            "transport",
        }

        for token in tokens:
            # Skip if it's a number, phone-like, or common item word
            if token.isdigit():
                continue
            if token.replace("+", "").replace("-", "").isdigit():
                continue
            if token in item_words:
                continue
            if len(token) < 2:
                continue
            # Found a potential name
            if token.isalpha():
                return token.capitalize()

        return "Customer"

    # ---------- due-date helpers ----------
    _WEEKDAYS = {
        "monday": 0,
        "mon": 0,
        "tuesday": 1,
        "tue": 1,
        "tues": 1,
        "wednesday": 2,
        "wed": 2,
        "thursday": 3,
        "thu": 3,
        "thurs": 3,
        "friday": 4,
        "fri": 4,
        "saturday": 5,
        "sat": 5,
        "sunday": 6,
        "sun": 6,
    }
    _MONTHS = {
        "jan": 1,
        "january": 1,
        "feb": 2,
        "february": 2,
        "mar": 3,
        "march": 3,
        "apr": 4,
        "april": 4,
        "may": 5,
        "jun": 6,
        "june": 6,
        "jul": 7,
        "july": 7,
        "aug": 8,
        "august": 8,
        "sep": 9,
        "sept": 9,
        "september": 9,
        "oct": 10,
        "october": 10,
        "nov": 11,
        "november": 11,
        "dec": 12,
        "december": 12,
    }

    _DUE_IN_PATTERN = re.compile(r"(?:due\s+)?in\s+(\d{1,3})\s*(?:days?|d)", re.IGNORECASE)
    _DUE_WEEKDAY_PATTERN = re.compile(
        r"due\s+(?:next\s+)?(?:on\s+)?(" + "|".join(_WEEKDAYS) + r")",
        re.IGNORECASE,
    )
    _DUE_MONTH_DAY_PATTERN = re.compile(
        r"due\s+(?:on\s+)?(" + "|".join(_MONTHS) + r")\s+(\d{1,2})",
        re.IGNORECASE,
    )

    def _extract_due_date(self, text: str) -> dt.datetime | None:
        """Extract due date from natural language.

        Supported:
            "tomorrow"                 → +1 day
            "due in 7 days"            → +7 days
            "in 14 days"               → +14 days
            "due next week"            → +7 days
            "due friday" / "due fri"   → next occurrence of that weekday
            "due march 5"              → specific calendar date
        """
        text_lower = text.lower()
        now = dt.datetime.now(dt.timezone.utc)

        # "tomorrow"
        if "tomorrow" in text_lower:
            return now + dt.timedelta(days=1)

        # "due next week"
        if "next week" in text_lower:
            return now + dt.timedelta(days=7)

        # "due in 7 days" / "in 14d"
        m = self._DUE_IN_PATTERN.search(text_lower)
        if m:
            days = min(int(m.group(1)), 365)
            return now + dt.timedelta(days=days)

        # "due friday" / "due next monday"
        m = self._DUE_WEEKDAY_PATTERN.search(text_lower)
        if m:
            target_day = self._WEEKDAYS[m.group(1).lower()]
            days_ahead = (target_day - now.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7  # next occurrence, not today
            return now + dt.timedelta(days=days_ahead)

        # "due march 5" / "due jan 15"
        m = self._DUE_MONTH_DAY_PATTERN.search(text_lower)
        if m:
            month = self._MONTHS[m.group(1).lower()]
            day = int(m.group(2))
            year = now.year
            try:
                target = dt.datetime(year, month, day, tzinfo=dt.timezone.utc)
                if target < now:
                    target = target.replace(year=year + 1)
                return target
            except ValueError:
                pass  # invalid day — fall through to None

        return None  # backend auto-defaults to 3 days

    def _extract_email(self, text: str) -> str | None:
        """
        Extract email address from text.

        Returns email address or None if not found.

        Examples:
            "jane@example.com" → "jane@example.com"
            "Send to john.doe@company.co.uk" → "john.doe@company.co.uk"
        """
        match = self.EMAIL_PATTERN.search(text)
        return match.group(0).lower() if match else None

    def _extract_invoice(
        self,
        text: str,
        *,
        caller_currency: str = "NGN",
    ) -> dict[str, object]:
        """Parse deterministic invoice grammar; never infer total-versus-unit prices.

        ``None`` unit prices retain the existing inventory/price-gathering contract.
        Unsafe input adds ``clarification`` and leaves the invoice amount at zero.
        """
        text = self._normalize_invoice_text(text)
        usd = bool(re.search(r"\$|\busd(?=\s|\d)|\bdollars?\b", text))
        ngn = bool(re.search(r"₦|\bngn(?=\s|\d)|\bnaira\b|\bn(?=\d)", text))
        currency = "USD" if caller_currency == "USD" or usd else "NGN"
        phone = self._extract_phone(text)
        email = self._extract_email(text)
        due = self._extract_due_date(text)
        body = re.sub(r"^invoice\s*", "", text).strip()
        phone_match = self._phone_match(body)
        if phone_match:
            body = body[: phone_match.start()] + " " + body[phone_match.end() :]
        body = self.EMAIL_PATTERN.sub("", body)
        body = re.sub(
            r"\b(?:due\s+)?tomorrow\b|\bdue\s+next\s+week\b|"
            r"\b(?:due\s+)?in\s+\d{1,3}\s*(?:days?|d)\b|"
            r"\bdue\s+(?:next\s+)?(?:on\s+)?(?:" + "|".join(self._WEEKDAYS) + r")\b|"
            r"\bdue\s+(?:on\s+)?(?:" + "|".join(self._MONTHS) + r")\s+\d{1,2}\b",
            "",
            body,
        )
        # A delimiter or first numeric/currency token ends the customer header.
        header = re.match(r"^([^,;:\d₦$]+?)(?=\s+(?:for\b|[-+]?\d|₦|\$|ngn\b|usd\b|n\d)|[,;:]|$)", body)
        name = "Customer"
        if header:
            name = re.sub(r"\s+(?:for|for the|wey buy|bought|bought the)\s*$", "", header.group(1)).strip()
            body = re.sub(r"^for\s+", "", body[header.end() :].lstrip(" ,;:"))
        elif self._MONEY.match(body.lstrip(" ,;:")):
            # Preserve the established amount-first format: "invoice 500, Monica fish".
            known = re.search(r"\b(?:" + "|".join(sorted(self.COMMON_NAMES)) + r")\b", body)
            if known:
                name = known.group()
                body = body[: known.start()] + body[known.end() :]
            body = re.sub(r"^(" + self._MONEY.pattern + r")\s*,\s*", r"\1 ", body)
        name = name.strip(" .,'") or "Customer"
        lines, clarifications, issues = self._parse_invoice_items(body, is_usd=currency == "USD")
        if usd and ngn:
            issues.append("mixed_currencies")
        if not lines:
            lines = [{"description": "Item", "quantity": 1, "unit_price": None}]
        total_amount = Decimal("0")
        if not issues and not clarifications and all(line["unit_price"] is not None for line in lines):
            total_amount = sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0"))
        entities = {
            "customer_name": name.title(),
            "amount": total_amount,
            "currency": currency,
            "due_date": due,
            "customer_phone": phone,
            "customer_email": email,
            "lines": lines,
        }
        if issues:
            entities["issues"] = sorted(set(issues))
            entities["clarification"] = {"kind": "invalid_invoice", "issues": entities["issues"]}
        elif len(clarifications) == 1:
            entities["clarification"] = clarifications[0]
        elif clarifications:
            entities["clarification"] = {"kind": "multiple_items", "items": clarifications}
        return entities

    _MONEY = re.compile(r"(?<![\w.])(?:(?:[₦$]|ngn|usd|n)\s*)?[+-]?\d[\d,]*(?:\.\d+)?k?(?![\w.])")
    _QUANTITY_WORDS = {
        **{word: digit for word, digit in DIGIT_WORDS.items() if word not in {"oh", "o"}},
        "ten": "10",
        "eleven": "11",
        "twelve": "12",
        "thirteen": "13",
        "fourteen": "14",
        "fifteen": "15",
        "sixteen": "16",
        "seventeen": "17",
        "eighteen": "18",
        "nineteen": "19",
        "twenty": "20",
    }

    @classmethod
    def _normalize_invoice_text(cls, text: str) -> str:
        text = text.lower().replace("’", "'").replace("×", " x ").replace("−", "-")
        text = re.sub(r"\b(at|for|qty|quantity)(?=\d)", r"\1 ", text)
        text = re.sub(r"\b(\d+)(shirts?|wigs?|shoes?|bags?|packs?|bottles?|chairs?)\b", r"\1 \2", text)
        text = re.sub(r"\bnaira\b", "ngn", text)
        text = re.sub(r"\b(?:ea|apiece)\b", "each", text)
        for pattern, number in cls.NUMBER_WORDS.items():
            text = re.sub(pattern, number, text)
        # General small spoken amounts, without conflating adjacent spoken phone digits.
        text = re.sub(
            r"\b(" + "|".join(cls._QUANTITY_WORDS) + r")\s+thousand\b",
            lambda m: str(int(cls._QUANTITY_WORDS[m.group(1)]) * 1000),
            text,
        )
        text = re.sub(
            r"\b(" + "|".join(cls._QUANTITY_WORDS) + r")\b",
            lambda m: cls._QUANTITY_WORDS[m.group(1)],
            text,
        )
        return re.sub(r"[^\S\n]+", " ", text).strip()

    @classmethod
    def _phone_match(cls, text: str) -> re.Match | None:
        # Grouped phones must have phone-like group sizes, not an adjacent item price.
        grouped = re.search(
            r"(?<!\w)(?:\+?234[ -]?[789]\d{2}[ -]\d{3}[ -]\d{4}|"
            r"0[789]\d{2}[ -]\d{3}[ -]\d{4}|0[789]\d[ -]\d{4}[ -]\d{4}|"
            r"0[789]\d{5}[ -]\d{4}|"
            r"\+\d{1,3}[ -]\d{3}[ -]\d{3}[ -]\d{4})(?!\d)",
            text,
        )
        if grouped:
            return grouped
        return re.search(r"(?<![\w\d])" + cls.PHONE_PATTERN.pattern + r"(?!\d)", text)

    @staticmethod
    def _money_value(raw: str) -> Decimal:
        raw = re.sub(r"^(?:[₦$]|ngn|usd|n)\s*", "", raw)
        if "," in raw and not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?k?", raw):
            raise ValueError("invalid_price")
        value = Decimal(raw.rstrip("k").replace(",", ""))
        if raw.endswith("k"):
            value *= 1000
        if value <= 0 or value != value.quantize(Decimal("0.01")):
            raise ValueError("invalid_price")
        return value

    def _parse_invoice_items(
        self,
        text: str,
        *,
        is_usd: bool = False,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[str]]:
        """Return lines, ambiguities, and issues.

        Each ambiguity's additive ``line_index`` identifies its zero-based entry
        in the returned lines, including when only one line needs clarification.
        Indices belong to this parse result and must be recomputed after edits.
        """
        lines: list[dict[str, object]] = []
        clarifications: list[dict[str, object]] = []
        issues: list[str] = []
        asserted_totals: list[Decimal] = []
        text = self._normalize_invoice_text(text)
        # Only valid thousands separators are protected; malformed numeric commas
        # stay together for validation rather than silently changing the amount.
        text = re.sub(r"(?<=\d),(?=\d)", "\u2009", text)
        chunks = re.split(r"[,;\n]|\s+and\s+(?=[₦$]?\d)|\s+plus\s+", text)
        # A comma immediately after a price is punctuation, not a separate item.
        for index in range(len(chunks) - 1):
            current = chunks[index].replace("\u2009", ",").strip()
            following = chunks[index + 1].strip()
            if self._MONEY.fullmatch(current) and following and not self._MONEY.search(following):
                chunks[index + 1] = chunks[index] + " " + following
                chunks[index] = ""
        for chunk in chunks:
            chunk = chunk.replace("\u2009", ",").strip(" .:?!")
            if not chunk:
                continue
            matches = list(self._MONEY.finditer(chunk))
            if lines and re.match(r"^(?:total|altogether|in all)\b", chunk):
                try:
                    expected = self._money_value(matches[0].group()) if len(matches) == 1 else None
                    actual = (
                        sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0"))
                        if all(line["unit_price"] is not None for line in lines)
                        else None
                    )
                    if expected is None or actual is None or expected != actual:
                        issues.append("conflicting_total")
                    if expected is not None:
                        asserted_totals.append(expected)
                except (ValueError, ArithmeticError):
                    issues.append("invalid_price")
                continue
            # Preserve unpunctuated legacy lists: "1000 wig 2000 shoe".
            if len(matches) > 1 and not re.search(r"\b(?:at|each|for|total|qty|quantity|x)\b|@", chunk):
                ends = [m.start() for m in matches[1:]] + [len(chunk)]
                if matches[0].start() == 0 and all(
                    re.search(r"[a-z]", chunk[match.end() : end]) for match, end in zip(matches, ends, strict=True)
                ):
                    for index, match in enumerate(matches):
                        end = matches[index + 1].start() if index + 1 < len(matches) else len(chunk)
                        sublines, subclarifications, subissues = self._parse_invoice_items(
                            chunk[match.start() : end],
                            is_usd=is_usd,
                        )
                        for clarification in subclarifications:
                            clarification["line_index"] += len(lines)
                        lines.extend(sublines)
                        clarifications.extend(subclarifications)
                        issues.extend(subissues)
                    continue
                if matches[0].start() > 0 and matches[-1].end() == len(chunk):
                    starts = [0] + [m.end() for m in matches[:-1]]
                    if all(
                        re.search(r"[a-z]", chunk[start : match.start()])
                        for start, match in zip(starts, matches, strict=True)
                    ):
                        for start, match in zip(starts, matches, strict=True):
                            sublines, subclarifications, subissues = self._parse_invoice_items(
                                chunk[start : match.end()],
                                is_usd=is_usd,
                            )
                            for clarification in subclarifications:
                                clarification["line_index"] += len(lines)
                            lines.extend(sublines)
                            clarifications.extend(subclarifications)
                            issues.extend(subissues)
                        continue
            line, clarification, issue = self._parse_invoice_item(chunk, is_usd=is_usd)
            if clarification:
                clarification["line_index"] = len(lines)
                clarifications.append(clarification)
            if line:
                lines.append(line)
            if issue:
                issues.append(issue)
        if asserted_totals and all(line["unit_price"] is not None for line in lines):
            actual = sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0"))
            if any(total != actual for total in asserted_totals):
                issues.append("conflicting_total")
        return lines, clarifications, issues

    def _parse_invoice_item(
        self,
        text: str,
        *,
        is_usd: bool,
    ) -> tuple[dict[str, object] | None, dict[str, object] | None, str | None]:
        quantity = 1
        explicit_quantity = False
        if re.search(r"(?<!\w)[+-]\s+\d", text):
            return None, None, "invalid_price"
        # Glued plural common nouns are probable shorthand, not arbitrary SKU digits.
        trailing = re.search(
            r"\b(shirts|wigs|shoes|bags|boxers|packs|bottles|chairs)(\d+(?:\.\d+)?)\b",
            text,
        )
        if trailing:
            if len(trailing.group(2)) > 7 or "." in trailing.group(2):
                return None, None, "invalid_quantity"
            quantity = int(trailing.group(2))
            explicit_quantity = True
            text = text[: trailing.start()] + trailing.group(1) + text[trailing.end() :]
        qty = re.search(r"\b(?:(?:qty|quantity)\s*[:=]?\s*|x\s+)([+-]?\d+(?:\.\d+)?)\b", text)
        if not qty:
            qty = re.search(r"\bfor\s+([+-]?\d+(?:\.\d+)?)\s+(?=[a-z])", text)
        if not qty:
            qty = re.search(
                r"\b(?:shirts|wigs|shoes|bags|boxers|packs|bottles|chairs)\s+"
                r"([+-]?\d{1,2}(?:\.\d+)?)(?=\s+(?:at|each|for|total)\b|$)",
                text,
            )
        if not qty and not trailing:
            qty = re.match(r"^([+-]?\d+(?:\.\d+)?)(?:\s*x\s+|\s+(?=[a-z]))", text)
            if qty and re.match(r"(?:ngn|usd|dollars?|for|at|total|each)\b", text[qty.end() :]):
                qty = None
            if qty and not re.search(r"\b(?:at|each|for|total)\b|@", text) and not trailing:
                raw = qty.group(1)
                if is_usd or len(raw.lstrip("+-")) >= 3:
                    qty = None
        if qty:
            raw_qty = Decimal(qty.group(1))
            if raw_qty != raw_qty.to_integral_value() or raw_qty <= 0 or raw_qty > 1000000:
                return None, None, "invalid_quantity"
            if explicit_quantity and quantity != int(raw_qty):
                return None, None, "conflicting_quantities"
            quantity = int(raw_qty)
            explicit_quantity = True
            # Remove only the numeric quantity, retaining "for" (total semantics)
            # and the noun when the quantity was written after the item.
            text = text[: qty.start(1)] + text[qty.end(1) :]
            text = re.sub(r"\b(?:qty|quantity|x)\s*[:=]?\s*(?=\s|$)", " ", text)
        if not 1 <= quantity <= 1000000:
            return None, None, "invalid_quantity"
        matches = list(self._MONEY.finditer(text))
        values: list[Decimal] = []
        try:
            values = [self._money_value(m.group()) for m in matches]
        except (ValueError, ArithmeticError):
            return None, None, "invalid_price"
        description = self._MONEY.sub(" ", text)
        description = re.sub(
            r"\b(?:at|each|for|total|totalling|totaling|altogether|in all|na|naira|ngn|usd|"
            r"dollars?|per (?:item|piece|unit)|unit price|price|costs?|amount|of|the)\b|[@=:]",
            " ",
            description,
        )
        description = re.sub(r"\s+", " ", description).strip(" .,-") or "Item"
        line = {"description": description.capitalize(), "quantity": quantity, "unit_price": None}
        if not values:
            return line, None, None
        unit = bool(re.search(r"\b(?:at|each|per (?:item|piece|unit)|unit price)\b|@", text))
        total = bool(re.search(r"\b(?:for|total|totalling|totaling|altogether|in all)\b", text))
        if len(values) > 1:
            # Only accept a separately stated total when it verifies the unit price.
            if len(values) == 2 and unit and total and values[0] * quantity == values[1]:
                line["unit_price"] = values[0]
                return line, None, None
            return line, None, "conflicting_prices"
        stated = values[0]
        if explicit_quantity and quantity != 1 and not unit and not total:
            return (
                line,
                {
                    "kind": "quantity_price",
                    "quantity": quantity,
                    "description": line["description"],
                    "stated_amount": stated,
                },
                None,
            )
        if unit and total:
            return line, None, "conflicting_price_semantics"
        try:
            price = resolve_unit_price(stated, quantity, "total" if total else "each")
        except ValueError:
            return line, None, "indivisible_total"
        line["unit_price"] = price
        return line, None, None

    def _extract_line_items(
        self,
        text: str,
        phone_variants: set[str],
        *,
        is_usd: bool = False,
    ) -> list[dict[str, object]]:
        """Compatibility helper using the same grammar as text and voice commands."""
        body = self._normalize_invoice_text(text)
        if body.startswith("invoice"):
            return self._extract_invoice(body, caller_currency="USD" if is_usd else "NGN")["lines"]
        for variant in sorted(phone_variants, key=len, reverse=True):
            body = re.sub(r"(?<!\d)\+?" + re.escape(variant) + r"(?!\d)", " ", body)
        lines, _, _ = self._parse_invoice_items(body, is_usd=is_usd)
        return lines

    def _extract_description(self, text: str) -> str:
        """Extract item description from text (for single-item invoices)."""
        # Look for "for <description>" pattern
        for_match = re.search(r"\bfor\s+([a-zA-Z][a-zA-Z\s]+?)(?:\s+due|\s*$)", text, re.IGNORECASE)
        if for_match:
            return for_match.group(1).strip().capitalize()

        # Default description
        return "Item"
