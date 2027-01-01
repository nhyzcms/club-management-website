"""Export only allow-listed failure evidence. Never copy raw browser artifacts."""
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile

ACTIONS = frozenset(("goto", "click", "fill", "waitForSelector", "press", "check", "expect",
                     "selectOption", "reload", "focus", "hover", "screenshot"))


def timeline(source):
    events = []
    with ZipFile(source) as archive:
        for info in archive.infolist():
            if not info.filename.endswith(".trace") or info.file_size > 16_000_000:
                continue
            with archive.open(info) as stream:
                for line in stream:
                    event = json.loads(line)
                    if event.get("type") == "before":
                        method = event.get("method")
                        events.append(method if method in ACTIONS else "other")
                    elif event.get("type") == "after" and event.get("error"):
                        events.append("error")
                    if len(events) >= 2000:
                        return events
    return events


def layout(source, destination):
    # Rebuild a coarse luminance map. No original text, image metadata or pixels copied.
    from PIL import Image

    with Image.open(source, formats=("PNG",)) as image:
        if image.width * image.height > 20_000_000:
            return
        grey = image.convert("L").resize((12, 8), Image.Resampling.BOX)
        blocks = Image.new("L", grey.size)
        blocks.putdata([(v // 32) * 36 for v in grey.get_flattened_data()])
        blocks.resize((360, 240), Image.Resampling.NEAREST).save(destination)


def export(source, directory, code):
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "failure.log"
    log.write_text(f"exit_code={int(code)}\n", encoding="utf-8")
    if not source:
        return
    for index, path in enumerate(sorted(Path(source).rglob("*-failed-*.png"))[:5]):
        try:
            layout(path, directory / f"layout-{index}.png")
        except (OSError, ValueError, ImportError):
            continue
    for index, path in enumerate(sorted(Path(source).rglob("trace.zip"))[:5]):
        try:
            events = timeline(path)
            with log.open("a", encoding="utf-8") as handle:
                handle.write(f"trace={index} events={len(events)} errors={events.count('error')}\n")
            (directory / f"trace-{index}.json").write_text(json.dumps(events), encoding="utf-8")
        except (OSError, BadZipFile, ValueError, TypeError, AttributeError, RuntimeError):
            continue
