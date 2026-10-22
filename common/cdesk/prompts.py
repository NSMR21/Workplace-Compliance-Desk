"""Prompt registry: prompts are versioned artifacts (L2).

Each prompt lives in ``prompts/<name>.<version>.yaml`` with a changelog. The active version
for each name is the ``default: true`` file unless overridden by PROMPT_VERSIONS
(e.g. ``draft=v2``) or, for evaluation runs only, by an admin-authorised per-run override.
Every LLM call records ``prompt_name`` + ``prompt_version`` + a content hash in run_steps.
"""
from __future__ import annotations

import hashlib
import string
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    system: str
    user: str
    temperature: float
    max_tokens: int
    sha: str

    def render(self, **kw) -> list[dict]:
        return [
            {"role": "system", "content": _fmt(self.system, kw)},
            {"role": "user", "content": _fmt(self.user, kw)},
        ]


def _fmt(tpl: str, kw: dict) -> str:
    # string.Template ($var) so that literal JSON braces in prompts need no escaping
    return string.Template(tpl).safe_substitute(**kw)


class PromptRegistry:
    def __init__(self, directory: str, overrides: str = ""):
        self.prompts: dict[tuple[str, str], Prompt] = {}
        self.defaults: dict[str, str] = {}
        for f in sorted(Path(directory).glob("*.yaml")):
            d = yaml.safe_load(f.read_text(encoding="utf-8"))
            sha = hashlib.sha256(f.read_bytes()).hexdigest()[:12]
            p = Prompt(d["name"], d["version"], d["system"], d["user"], float(d.get("temperature", 0)),
                       int(d.get("max_tokens", 1200)), sha)
            self.prompts[(p.name, p.version)] = p
            if d.get("default"):
                self.defaults[p.name] = p.version
        for item in filter(None, (s.strip() for s in overrides.split(","))):
            name, ver = item.split("=")
            if (name, ver) not in self.prompts:
                raise ValueError(f"PROMPT_VERSIONS references unknown prompt {name}.{ver}")
            self.defaults[name] = ver

    def get(self, name: str, overrides: dict[str, str] | None = None) -> Prompt:
        ver = (overrides or {}).get(name) or self.defaults[name]
        return self.prompts[(name, ver)]

    def active(self, overrides: dict[str, str] | None = None) -> dict[str, str]:
        out = dict(self.defaults)
        out.update({k: v for k, v in (overrides or {}).items() if (k, v) in self.prompts})
        return out

    def versions(self) -> list[dict]:
        return [{"name": n, "version": v, "sha": p.sha, "default": self.defaults.get(n) == v}
                for (n, v), p in sorted(self.prompts.items())]
