from src.dtop import CpuTimes, cpu_usage, parse_cpu_line, parse_process_line


def test_parse_cpu_line_total():
    sample = "cpu  100 0 50 850 0 0 0 0 0 0"
    times = parse_cpu_line(sample)
    assert times.user == 100
    assert times.system == 50
    assert times.idle == 850
    assert times.total == 1000


def test_cpu_usage_delta():
    prev = CpuTimes(100, 0, 50, 850, 0, 0, 0, 0)
    curr = CpuTimes(200, 0, 70, 880, 0, 0, 0, 0)
    usage = cpu_usage(prev, curr)
    assert abs(usage - 80.0) < 1e-6


def test_parse_process_line():
    row = parse_process_line("1234 python 5.0 1.2 S 20 0 /usr/bin/python -m http.server")
    assert row
    assert row.pid == 1234
    assert row.name == "python"
    assert row.command.startswith("/usr/bin/python")
    assert row.cpu == 5.0
    assert row.mem == 1.2
    assert row.state == "S"
    assert row.priority == 20
    assert row.nice == 0
