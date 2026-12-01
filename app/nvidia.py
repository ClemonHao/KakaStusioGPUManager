"""Shared NVIDIA command runner for interactive and Windows service environments."""
from __future__ import annotations

import ntpath
import os
import platform
import shutil
import subprocess


def nvidia_smi_executable() -> str:
    windows = platform.system() == 'Windows'
    override = os.environ.get('KAKA_NVIDIA_SMI')
    if override:
        # A single executable path, never command text or shell arguments.
        absolute = ntpath.isabs(override) if windows else os.path.isabs(override)
        if not absolute or not os.path.isfile(override):
            raise FileNotFoundError('KAKA_NVIDIA_SMI must name an existing absolute executable path')
        return override

    executable = shutil.which('nvidia-smi.exe' if windows else 'nvidia-smi')
    if executable:
        return executable
    if windows:
        # SCM often has a smaller PATH than an interactive PowerShell session.
        root = os.environ.get('SystemRoot', r'C:\Windows')
        candidates = [ntpath.join(root, 'System32', 'nvidia-smi.exe')]
        for variable in ('ProgramW6432', 'ProgramFiles'):
            folder = os.environ.get(variable)
            if folder:
                candidates.append(ntpath.join(folder, 'NVIDIA Corporation', 'NVSMI', 'nvidia-smi.exe'))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
    # Let subprocess report FileNotFoundError consistently on all platforms.
    return 'nvidia-smi.exe' if windows else 'nvidia-smi'


def run_nvidia_smi(arguments: list[str], timeout: float):
    options = {}
    if platform.system() == 'Windows':
        options['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    return subprocess.run(
        [nvidia_smi_executable(), *arguments], capture_output=True, text=True,
        encoding='utf-8-sig', errors='replace', timeout=timeout, check=False, **options,
    )
