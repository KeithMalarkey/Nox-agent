"""Guardrail policies: workspace, images, paths, shell, URLs."""

from __future__ import annotations

import fnmatch
import ipaddress
import re
import socket
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from ..config import GuardrailsConfig

_DANGEROUS_SHELL = (
    re.compile(r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+/(?:\s|$|\*)"),
    re.compile(r"\brm\s+-rf\s+(?:~|\$home)(?:\s|$)"),
    re.compile(r"\b(?:curl|wget)\b[^|]*\|\s*(?:sh|bash|zsh)\b"),
    re.compile(r"\bbase64\s+-d\b[^|]*\|\s*(?:sh|bash|zsh)\b"),
    re.compile(r"\bchmod\s+-r\s+777\s+/(?:\s|$)"),
    re.compile(r"\b(?:shutdown|reboot|poweroff|halt)\b"),
    re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b"),
    re.compile(r"\bdd\s+if=.*\bof=/dev/"),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:"),
)


class PolicyEngine:
    def __init__(self, config: GuardrailsConfig | None = None) -> None:
        self.config = config or GuardrailsConfig()

    # ------------------------------------------------------------- workspace
    def check_workspace(self, workspace: str | Path) -> tuple[bool, str]:
        root = self.config.workspace_root
        if not root:
            return True, ""
        root_path = Path(root).expanduser().resolve()
        target = Path(workspace).expanduser().resolve()
        if target == root_path or root_path in target.parents:
            return True, ""
        return False, f"workspace must be under {root_path}"

    # ----------------------------------------------------------------- image
    def check_image(self, image: str | None) -> tuple[bool, str]:
        if not image:
            return False, "image is required"
        allowed = self.config.allowed_images
        if not allowed:
            return True, ""
        if image in allowed:
            return True, ""
        return False, f"image {image!r} is not in the allowlist"

    # ------------------------------------------------------------------ paths
    def check_read(self, path: str) -> tuple[bool, str]:
        return self._check_path(path, self.config.protected_read, "read")

    def check_write(self, path: str) -> tuple[bool, str]:
        return self._check_path(path, self.config.protected_write, "write")

    def _check_path(self, path: str, patterns: list[str], action: str) -> tuple[bool, str]:
        normalized = path.replace("\\", "/")
        if normalized.startswith("/") or (
            len(normalized) >= 2 and normalized[1] == ":"
        ):
            return False, f"{action} denied: path must be workspace-relative"
        parts = PurePosixPath(normalized).parts
        if ".." in parts:
            return False, f"{action} denied: path escapes workspace"
        for pattern in patterns:
            if fnmatch.fnmatch(normalized, pattern):
                return False, f"{action} denied by protected pattern {pattern!r}"
        return True, ""

    # ----------------------------------------------------------------- shell
    def check_shell(self, cmd: str) -> tuple[bool, str]:
        # Normalize whitespace so "rm   -rf  /" cannot bypass substring checks.
        normalized = " ".join(cmd.lower().split())
        for pattern in self.config.deny_shell_patterns:
            if " ".join(pattern.lower().split()) in normalized:
                return False, f"shell command denied by pattern {pattern!r}"
        for pattern in _DANGEROUS_SHELL:
            if pattern.search(normalized):
                return False, "shell command denied by dangerous-command policy"
        return True, ""

    # ------------------------------------------------------------------- urls
    def check_url(self, url: str) -> tuple[bool, str]:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False, "only http/https URLs are allowed"
        host = parsed.hostname
        if not host:
            return False, "URL has no host"
        if not self.config.allow_private_urls:
            if host.lower() in {"localhost", "localhost.localdomain"}:
                return False, "localhost URLs are not allowed"
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError as exc:
                return False, f"cannot resolve host: {exc}"
            for info in infos:
                address = info[4][0]
                try:
                    ip = ipaddress.ip_address(address)
                except ValueError:
                    continue
                if ip.is_private or ip.is_loopback or ip.is_link_local:
                    return False, f"private address not allowed: {address}"
                if ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                    return False, f"reserved address not allowed: {address}"
                if not ip.is_global:
                    return False, f"non-global address not allowed: {address}"
        return True, ""
