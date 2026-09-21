from html.parser import HTMLParser

from aiogram.types import MessageEntity

TAGS = {
    "b": "bold", "strong": "bold", "i": "italic", "em": "italic",
    "u": "underline", "s": "strikethrough", "del": "strikethrough",
    "blockquote": "blockquote", "code": "code", "pre": "pre",
}


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class TelegramHTML(HTMLParser):
    """Read a small HTML subset into Telegram's native text/entity representation."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.text_offset = 0
        self.stack: list[tuple[str, str, int]] = []
        self.entities: list[MessageEntity] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)
        self.text_offset += utf16_length(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in TAGS:
            self.stack.append((tag, TAGS[tag], self.text_offset))
        elif tag == "br":
            self.handle_data("\n")
        else:
            # Unsupported markup remains ordinary text, never a Telegram command/tag.
            self.handle_data(self.get_starttag_text())

    def finish_entity(self) -> None:
        _tag, kind, start = self.stack.pop()
        if self.text_offset > start:
            self.entities.append(MessageEntity(type=kind, offset=start, length=self.text_offset-start))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack)-1, -1, -1):
            if self.stack[index][0] == tag:
                # Repair crossed/unclosed tags instead of passing invalid markup to Telegram.
                while len(self.stack) > index:
                    self.finish_entity()
                return
        if tag not in TAGS:
            self.handle_data(f"</{tag}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag == "br":
            self.handle_data("\n")
        elif tag not in TAGS:
            self.handle_data(self.get_starttag_text())

    def handle_comment(self, data: str) -> None:
        self.handle_data(f"<!--{data}-->")

    def render(self) -> tuple[str, list[MessageEntity]]:
        self.close()
        while self.stack:
            self.finish_entity()
        ordered = sorted(self.entities, key=lambda entity: (
            {"pre": 0, "code": 1}.get(entity.type, 2), entity.offset, -entity.length,
        ))
        accepted = []
        seen = set()
        for entity in ordered:
            key = (entity.type, entity.offset, entity.length)
            if key in seen:
                continue
            # Code/pre cannot overlap other styles, and blockquotes cannot be nested.
            if any(
                entity.offset < previous.offset + previous.length
                and previous.offset < entity.offset + entity.length
                and (
                    entity.type in {"code", "pre"} or previous.type in {"code", "pre"}
                    or entity.type == previous.type == "blockquote"
                )
                for previous in accepted
            ):
                continue
            seen.add(key)
            accepted.append(entity)
        return "".join(self.parts), sorted(accepted, key=lambda entity: (entity.offset, -entity.length))


def chunks(text: str, limit: int = 3500):
    if limit < 2:
        raise ValueError("Message limit must be at least two UTF-16 units")
    while text:
        size = 0
        end = 0
        for character in text:
            units = 2 if ord(character) > 0xFFFF else 1
            if size + units > limit:
                break
            size += units
            end += 1
        if end < len(text):
            boundary = text.rfind("\n", 0, end)
            if boundary > end // 2:
                end = boundary + 1
        yield text[:end]
        text = text[end:]


def formatted_chunks(html: str, limit: int = 3500):
    parser = TelegramHTML()
    parser.feed(html)
    text, entities = parser.render()
    start = 0
    for part in chunks(text, limit):
        end = start + utf16_length(part)
        cropped = []
        for entity in entities:
            left = max(start, entity.offset)
            right = min(end, entity.offset + entity.length)
            if left < right:
                cropped.append(MessageEntity(type=entity.type, offset=left-start, length=right-left))
        if part.strip():
            yield part, cropped
        start = end
