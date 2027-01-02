"""Fit a small line ranker using executable, generated defects only.

This script has no corpus argument. It never imports a project or reads review
reports. Run in a disposable network-disabled directory. The output is a
candidate model for the local context selector, never a correctness label.
"""
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile


@dataclass(frozen=True)
class Exercise:
    name: str
    answer: str
    good: str
    mutant: str
    expected: str


TRAIN = (
    Exercise('packing', 'count', 'return (n + 3) // 4', 'return n // 4', 'len(range(0, n, 4))'),
    Exercise('discount', 'price', 'return n - min(n, 3)', 'return n - 3', 'max(0, n - 3)'),
    Exercise('odd', 'parity', 'return n % 2 != 0', 'return n % 2 == 0', 'bool(n & 1)'),
    Exercise('scale', 'span', 'return n * 3', 'return n + 3', 'sum([n] * 3)'),
    Exercise('nonempty', 'present', 'return n > 0', 'return n >= 0', 'bool(list(range(n)))'),
    Exercise('initial', 'text', 'return str(n)[0]', 'return str(n)[-1]', 'next(iter(str(n)))'),
    Exercise('omit', 'tail', 'return numbers[1:]', 'return numbers[:-1]', 'list(range(1, n))'),
    Exercise('total', 'amount', 'return sum(numbers)', 'return len(numbers)', 'n * (n - 1) // 2'),
    Exercise('copy', 'repeat', 'return [1] * n', 'return [1] * (n + 1)', '[1 for _ in range(n)]'),
    Exercise('cap', 'limit', 'return min(n, 10)', 'return max(n, 10)', 'n if n < 10 else 10'),
)
VALIDATE = (
    Exercise('inclusive', 'interval', 'return len(numbers) + 1', 'return len(numbers)', 'len(list(range(n + 1)))'),
    Exercise('rotate', 'turn', 'return numbers[1:] + numbers[:1]', 'return numbers[-1:] + numbers[:-1]', 'list(range(1, n)) + ([0] if n else [])'),
    Exercise('eligible', 'qualifies', 'return n >= 7', 'return n > 7', 'n in range(7, 61)'),
    Exercise('remainder', 'remaining', 'return n % 5', 'return n // 5', 'divmod(n, 5)[1]'),
)
FEATURES = ('return ', 'if ', ' == ', ' != ', ' > ', ' >= ', ' + ', ' - ', '[', '(', 'len(', ' = ')


def program(exercise, changed, seed):
    statement = exercise.mutant if changed else exercise.good
    names = ['values', 'index', 'items', 'sequence']
    variable = names[seed % len(names)]
    lines = [
        f'def {exercise.answer}(n):',
        '    """Compute a result for a nonnegative argument."""',
        f'    {variable} = list(range(n))',
        '    if n < 0:',
        '        raise ValueError(n)',
    ]
    expression = statement.removeprefix('return ').replace('numbers', variable)
    if seed == 0:
        lines.extend(['    if n > 100:', '        return None', '    return ' + expression])
    elif seed == 1:
        lines.extend(['    answer = ' + expression, '    return answer'])
    elif seed == 2:
        lines.extend(['    cache = {}', '    cache[n] = ' + expression, '    return cache[n]'])
    else:
        lines.extend(['    if (computed := (' + expression + ')) is None:',
                      '        return None', '    return computed'])

    return lines


def trial(exercise, seed, root):
    bad = program(exercise, True, seed)
    good = program(exercise, False, seed)
    changed, = [i for i in range(len(bad)) if bad[i] != good[i]]
    inputs = list(range(61))
    test = f"""
for n in {inputs!r}:
    expected = {exercise.expected}
    actual = {exercise.answer}(n)
    if actual != expected:
        print(repr((n, expected, actual)))
        break
else:
    print("pass")
"""
    outcomes = []

    for source in (bad, good, good, bad):
        file = root / 'exercise.py'
        file.write_text('\n'.join(source) + '\n' + test)
        result = subprocess.run([sys.executable, '-ISB', file], env={}, text=True,
                                timeout=4, capture_output=True, check=True)
        if result.stderr:
            raise ValueError('unexpected diagnostic')

        outcomes.append(result.stdout.strip())

    if not outcomes[0] or outcomes[0] == 'pass' or outcomes != [outcomes[0], 'pass', 'pass', outcomes[0]]:
        return None

    receipt = dict(task=exercise.name, seed=seed, bad=bad, good=good,
                   line=changed + 1, check=test, outcomes=outcomes)

    return receipt


def fit(records):
    positive = Counter()
    background = Counter()

    for record in records:
        for index, line in enumerate(record['bad'], 1):
            group = positive if index == record['line'] else background
            group.update(feature for feature in FEATURES if feature in line)
            group['total'] += 1

    weights = {}

    for feature in FEATURES:
        prob = (positive[feature] + 1) / (positive['total'] + 2)
        base = (background[feature] + 1) / (background['total'] + 2)
        weights[feature] = round(10 * math.log(prob / base))

    return weights


def main():
    if len(sys.argv) != 2:
        raise SystemExit('Pass a fresh private output directory')

    folder = Path(sys.argv[1])
    folder.mkdir(mode=0o700)
    if {x.name for x in TRAIN}.intersection(x.name for x in VALIDATE):
        raise ValueError('split overlap')

    with tempfile.TemporaryDirectory(dir=folder) as temp:
        for name, exercises in [('training', TRAIN), ('validation', VALIDATE)]:
            rows = []
            seen = set()

            for task in exercises:
                for seed in range(4):
                    receipt = trial(task, seed, Path(temp))
                    if receipt is None:
                        continue

                    if receipt['outcomes'][0] == 'pass':
                        raise ValueError('missing witness')

                    key = tuple(receipt['bad'])
                    if key in seen:
                        continue

                    seen.add(key)
                    rows.append(receipt)

            if {row['task'] for row in rows} != {task.name for task in exercises}:
                raise ValueError('unverified task')

            (folder / (name + '.json')).write_text(json.dumps(rows, indent=2) + '\n')
            if name == 'training':
                weights = fit(rows)
                (folder / 'weights.json').write_text(json.dumps(weights, indent=2) + '\n')

            hits = 0

            for row in rows:
                scores = [sum(value for key, value in weights.items() if key in line) for line in row['bad']]
                hits += scores.index(max(scores)) + 1 == row['line']

            print(name, len(exercises), 'families', len(rows), 'witnesses', hits, 'top lines')

    print(hashlib.sha256((folder / 'weights.json').read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
