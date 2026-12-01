"""Windows behavior simulated on any host; no NVIDIA driver required."""
import subprocess

import pytest

from app import nvidia
from app.agents.client import detect_gpus
from app.agents.config import AgentConfig
from app.gpus import probe_nvidia_smi


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(nvidia.platform, 'system', lambda: 'Windows')
    monkeypatch.delenv('KAKA_NVIDIA_SMI', raising=False)
    monkeypatch.setattr(nvidia.shutil, 'which', lambda _: None)
    monkeypatch.setenv('SystemRoot', r'C:\Windows')
    monkeypatch.setenv('ProgramW6432', r'C:\Program Files')
    monkeypatch.setenv('ProgramFiles', r'C:\Program Files (x86)')


@pytest.mark.parametrize('path', [
    r'C:\Windows\System32\nvidia-smi.exe',
    r'C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe',
    r'C:\Program Files (x86)\NVIDIA Corporation\NVSMI\nvidia-smi.exe',
])
def test_windows_service_finds_driver_without_path(windows, monkeypatch, path):
    monkeypatch.setattr(nvidia.os.path, 'isfile', lambda candidate: candidate == path)
    assert nvidia.nvidia_smi_executable() == path


def test_windows_path_precedes_fallback(windows, monkeypatch):
    monkeypatch.setattr(nvidia.shutil, 'which', lambda name: r'D:\Tools\nvidia-smi.exe' if name == 'nvidia-smi.exe' else None)
    assert nvidia.nvidia_smi_executable() == r'D:\Tools\nvidia-smi.exe'


def test_explicit_executable_is_one_argument_without_shell(windows, monkeypatch):
    path = r'D:\GPU Tools\nvidia-smi.exe'
    monkeypatch.setenv('KAKA_NVIDIA_SMI', path)
    monkeypatch.setattr(nvidia.os.path, 'isfile', lambda candidate: candidate == path)
    def run(command, **options):
        assert command == [path, '--query-gpu=uuid', '--format=csv,noheader']
        assert options['creationflags'] == 0x08000000
        assert options['encoding'] == 'utf-8-sig'
        assert options['errors'] == 'replace'
        assert options['timeout'] == 5
        assert not options.get('shell')
        return subprocess.CompletedProcess(command, 0, 'GPU-A\r\nGPU-B\r\nGPU-A\r\n', '')
    monkeypatch.setattr(nvidia.subprocess, 'run', run)
    assert [g.gpu_uuid for g in detect_gpus('windows-node')] == ['GPU-A', 'GPU-B']


@pytest.mark.parametrize('path', ['nvidia-smi.exe', r'D:\missing.exe', r'D:\Tools\nvidia-smi.exe --help'])
def test_invalid_override_never_runs_or_reports_idle(windows, monkeypatch, path):
    monkeypatch.setenv('KAKA_NVIDIA_SMI', path)
    monkeypatch.setattr(nvidia.os.path, 'isfile', lambda _: False)
    monkeypatch.setattr(nvidia.subprocess, 'run', lambda *a, **k: pytest.fail('Invalid executable was run'))
    assert detect_gpus('windows-node') == []
    assert probe_nvidia_smi('GPU-A', 3).error_code == 'nvidia_smi_unavailable'


def test_wddm_missing_metrics_stay_unknown(windows, monkeypatch):
    monkeypatch.setattr(nvidia.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a, 0,
        'GPU-A, NVIDIA RTX, [N/A], 24576, 1024, [Not Supported]\r\n', ''))
    sample = probe_nvidia_smi('GPU-A', 3)
    assert sample.status == 'online'
    assert sample.utilization_percent is None
    assert sample.temperature_c is None
    assert sample.memory_used_mib == 1024


def test_non_windows_keeps_native_process_options(monkeypatch):
    monkeypatch.setattr(nvidia.platform, 'system', lambda: 'Linux')
    monkeypatch.delenv('KAKA_NVIDIA_SMI', raising=False)
    monkeypatch.setattr(nvidia.shutil, 'which', lambda _: '/usr/bin/nvidia-smi')
    def run(command, **options):
        assert command[0] == '/usr/bin/nvidia-smi'
        assert 'creationflags' not in options
        return subprocess.CompletedProcess(command, 0, 'GPU-A\n', '')
    monkeypatch.setattr(nvidia.subprocess, 'run', run)
    assert len(detect_gpus('linux-node')) == 1


def test_powershell_utf8_bom_and_chinese_config(tmp_path):
    path = tmp_path/'agent.yaml'
    path.write_text('name: Windows 计算节点\nhub_fingerprint: "'+'a'*64+'"\n', encoding='utf-8-sig')
    assert AgentConfig.load(path).name == 'Windows 计算节点'
