import sys

sys.path.insert(0, ".")

import make


def test_format_parser_accepts_python_scope():
    parser = make.build_parser()
    args = parser.parse_args(["format", "--scope", "python", "--check"])

    assert args.scope == "python"
    assert args.check is True
