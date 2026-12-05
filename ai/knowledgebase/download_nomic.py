"""Download and verify the pinned Nomic v1.5 FP16 ONNX embedding model."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import requests


REVISION = "e9b6763023c676ca8431644204f50c2b100d9aab"
FILES = {
    "config.json": "9ab00bd92cee80a569f708140b7b6c1661a65891ff3765b1519e181ba2f2c92b",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
    "tokenizer_config.json": "d7e0000bcc80134debd2222220427e6bf5fa20a669f40a0d0d1409cc18e0a9bc",
    "special_tokens_map.json": "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a",
    "onnx/model_fp16.onnx": "cf5b5a86edb00f895561803cfc04729090a958340b8ca2ad76c143f565f6bb04",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(output_dir: Path) -> None:
    for name, expected in FILES.items():
        destination = output_dir / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and sha256_file(destination) == expected:
            print(f"Verified {name} ({destination.stat().st_size} bytes)", flush=True)
            continue
        partial = destination.with_name(destination.name + ".part")
        url = f"https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/{REVISION}/{name}"
        for attempt in range(5):
            offset = partial.stat().st_size if partial.exists() else 0
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            try:
                with requests.get(url, headers=headers, stream=True,
                                  timeout=(30, 180)) as response:
                    response.raise_for_status()
                    if response.status_code == 206 and offset:
                        mode = "ab"
                    else:
                        mode = "wb"
                    with partial.open(mode) as handle:
                        for chunk in response.iter_content(1024 * 1024):
                            if chunk:
                                handle.write(chunk)
                if sha256_file(partial) != expected:
                    partial.unlink(missing_ok=True)
                    raise ValueError(f"SHA-256 mismatch for {name}")
                partial.replace(destination)
                print(f"Downloaded {name} ({destination.stat().st_size} bytes)", flush=True)
                break
            except requests.RequestException:
                if attempt == 4:
                    raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Local directory outside Git for model weights")
    args = parser.parse_args()
    download(args.output_dir)


if __name__ == "__main__":
    main()
