"""Сборка универсального Python-плагина с версией из Git-тега."""
import argparse
from pathlib import Path
import re


def build_release(tag, output_dir):
    match = re.fullmatch(r"v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))", tag)
    if match is None:
        raise ValueError("Expected a release tag in the form vX.Y.Z")
    version = match.group(1)
    source = Path(__file__).resolve().parents[1] / "zmod_orca_any.py"
    content = source.read_text(encoding="utf-8")
    # Метаданные Orca и версия, возвращаемая агентом, должны совпадать.
    for prefix in ("# version", "VERSION"):
        content, count = re.subn(
            rf'^{prefix} = "[^"\n]*"$',
            f'{prefix} = "{version}"', content, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Expected exactly one {prefix} declaration")
    compile(content, source.name, "exec")
    output_dir = Path(output_dir)
    target = output_dir / source.name
    if target.resolve() == source.resolve():
        raise ValueError("Release output must not overwrite the source")
    output_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    print(build_release(args.tag, args.output_dir))
