"""Local Nomic ONNX embeddings; no Ollama service or model API is required."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Sequence

import numpy as np


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class NomicOnnxEmbedder:
    """Encode documents and queries with the model card's task prefixes."""

    protocol = "nomic-v1.5-onnx-fp16-search-mean-layernorm-l2-v1"
    batch_size_limit = 512
    max_workers = 1

    def __init__(self, *, model_dir: Path, model: str, model_id: str,
                 dimensions: int, revision: str, weights_sha256: str,
                 tokenizer_sha256: str, max_sequence_tokens: int = 4096,
                 batch_tokens: int = 8192, device: str = "cuda",
                 expected_digest: str | None = None):
        if (not model or not model_id or dimensions != 768 or
                not 1 <= max_sequence_tokens <= 8192 or batch_tokens < max_sequence_tokens or
                device not in {"cuda", "cpu"}):
            raise ValueError("Invalid Nomic embedding configuration")
        self.model = model
        self.model_id = model_id
        self.dimensions = dimensions
        self.revision = revision
        self.max_sequence_tokens = max_sequence_tokens
        self.batch_tokens = batch_tokens
        self.expected_digest = expected_digest
        self.weight_path = model_dir / "onnx" / "model_fp16.onnx"
        self.tokenizer_path = model_dir / "tokenizer.json"
        for path, expected in ((self.weight_path, weights_sha256),
                               (self.tokenizer_path, tokenizer_sha256)):
            if not path.is_file():
                raise FileNotFoundError(f"Nomic model file missing: {path}")
            actual = _sha256_file(path)
            if actual != expected:
                raise ValueError(f"Nomic model file SHA-256 mismatch: {path.name}")
        contract = (f"nomic|{revision}|{weights_sha256}|{tokenizer_sha256}|"
                    f"{dimensions}|{max_sequence_tokens}|{self.protocol}")
        self._digest = hashlib.sha256(contract.encode("ascii")).hexdigest()

        import onnxruntime as ort
        from tokenizers import Tokenizer

        if device == "cuda":
            ort.preload_dlls()
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(8, os.cpu_count() or 1)
        options.log_severity_level = 3
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if device == "cuda" else ["CPUExecutionProvider"]
        self.session = ort.InferenceSession(str(self.weight_path), sess_options=options,
                                            providers=providers)
        if device == "cuda" and "CUDAExecutionProvider" not in self.session.get_providers():
            raise RuntimeError("Nomic CUDA inference is unavailable; set device: cpu explicitly")
        self.tokenizer = Tokenizer.from_file(str(self.tokenizer_path))
        self.tokenizer.enable_truncation(max_length=max_sequence_tokens)

    def digest(self) -> str:
        return self._digest

    def embed(self, texts: Sequence[str], *, task: str = "document") -> np.ndarray:
        if not texts or task not in {"document", "query"}:
            raise ValueError("Embedding needs text and a document or query task")
        if self.expected_digest and self.digest() != self.expected_digest:
            raise ValueError("Nomic model differs from PostgreSQL registration")
        prefix = "search_document: " if task == "document" else "search_query: "
        encodings = self.tokenizer.encode_batch([prefix + text for text in texts])
        order = sorted(range(len(encodings)), key=lambda index: len(encodings[index].ids))
        vectors = np.empty((len(texts), self.dimensions), dtype=np.float32)
        position = 0
        while position < len(order):
            end = position + 1
            while end < len(order) and end - position < 64:
                length = len(encodings[order[end]].ids)
                if (end - position + 1) * length > self.batch_tokens:
                    break
                end += 1
            indices = order[position:end]
            # The exported rotary-position graph requires an even sequence
            # length for long inputs. Padding to eight also keeps CUDA aligned.
            longest = max(len(encodings[index].ids) for index in indices)
            length = (longest + 7) // 8 * 8
            ids = np.zeros((len(indices), length), dtype=np.int64)
            mask = np.zeros_like(ids)
            for row, index in enumerate(indices):
                token_ids = encodings[index].ids
                ids[row, :len(token_ids)] = token_ids
                mask[row, :len(token_ids)] = 1
            hidden = self.session.run(None, {
                "input_ids": ids,
                "token_type_ids": np.zeros_like(ids),
                "attention_mask": mask,
            })[0]
            if hidden.shape != (len(indices), length, self.dimensions):
                raise ValueError("Nomic ONNX output dimensions changed")
            pooled = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1)[:, None]
            pooled = pooled.astype(np.float32, copy=False)
            pooled -= pooled.mean(axis=1, keepdims=True)
            pooled /= np.sqrt(pooled.var(axis=1, keepdims=True) + 1e-5)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            if not np.isfinite(pooled).all() or np.any(norms == 0):
                raise ValueError("Nomic returned invalid embedding vectors")
            vectors[indices] = pooled / norms
            position = end
        return vectors
