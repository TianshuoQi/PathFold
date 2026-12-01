"""One entry point for generation, selection, benchmarks and offline replay."""
import argparse
import importlib
from pathlib import Path
import sys
import unittest

COMMANDS = {
    'generate': 'generate', 'materialize': 'materialize', 'estimate': 'estimate',
    'generate-plans': 'generate_rewrites', 'price': 'generated_costs',
    'select': 'select', 'benchmark': 'benchmark', 'history': 'history', 'replay': 'replay',
    'run': 'pipeline', 'report': 'report', 'manual': 'manual', 'manual-time': 'manual_timing', 'ldbc': 'ldbc',
    'indexed': 'indexed',
    'check-rewrites': 'check_automatic_rewrites',
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=[*COMMANDS, 'test'])
    if not argv or argv[0] in ('-h', '--help'):
        parser.print_help()
        return 0
    command = parser.parse_args(argv[:1]).command
    if command == 'test':
        if argv[1:]:
            parser.error('test takes no extra arguments')
        root = Path(__file__).resolve().parents[1]
        suite = unittest.defaultTestLoader.discover(str(root / 'selection/tests'), top_level_dir=str(root))
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    if command in ('generate-plans', 'price', 'select') and not any(
            flag in argv[1:] for flag in ('-h', '--help')):
        from .run_storage import configure_environment, validate_destination
        output_parser = argparse.ArgumentParser(add_help=False)
        output_parser.add_argument('--output', required=True)
        output_args, _ = output_parser.parse_known_args(argv[1:])
        output = validate_destination(output_args.output)
        # Generation deliberately requires an absent output directory.
        configure_environment(output.parent / ('.' + output.name + '-runtime'))
    return importlib.import_module('.' + COMMANDS[command], 'selection').main(argv[1:])


if __name__ == '__main__':
    raise SystemExit(main())
