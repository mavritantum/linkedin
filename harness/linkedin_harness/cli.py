import argparse
import json
from pathlib import Path
from .core import audit, draft, lint, metrics_summary, recommend


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main():
    parser = argparse.ArgumentParser(description='Local LinkedIn audit and editorial assistant')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('audit', 'draft', 'recommend'):
        p = sub.add_parser(name)
        p.add_argument('profile')
        if name == 'draft':
            p.add_argument('--facts', nargs='+', required=True)
            p.add_argument('--kind', choices=['post', 'comment', 'about'], default='post')
            p.add_argument('--language', choices=['ru', 'en'], default='ru')
            p.add_argument('--context', default='', help='Original post text, required for comments')
        if name == 'recommend':
            p.add_argument('--metrics')
            p.add_argument('--state')
            p.add_argument('--today')
    p = sub.add_parser('lint')
    p.add_argument('file')
    p.add_argument('--max-words', type=int, default=180)
    p = sub.add_parser('metrics')
    p.add_argument('file')
    args = parser.parse_args()
    try:
        if args.command == 'audit':
            result = audit(read(args.profile))
        elif args.command == 'draft':
            result = draft(read(args.profile), args.facts, args.kind, args.language, args.context)
        elif args.command == 'recommend':
            result = recommend(read(args.profile), read(args.metrics) if args.metrics else [], read(args.state) if args.state else {}, args.today)
        elif args.command == 'lint':
            result = lint(Path(args.file).read_text(encoding='utf-8'), args.max_words)
        else:
            result = metrics_summary(read(args.file))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
