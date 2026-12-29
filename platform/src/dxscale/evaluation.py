"""Offline regression gates for saved run artifacts; never calls a model or tools."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_BYTES = 8 * 1024 * 1024


class EvaluationError(ValueError):
    """Safe machine-readable validation failure, without artifact contents."""


def read_json(path: Path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise EvaluationError('input_too_large')
    try:
        return json.loads(raw, parse_constant=lambda _: invalid_json(), parse_float=finite_float)
    except (ValueError, UnicodeError) as exc:
        raise EvaluationError('invalid_json') from exc


def finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise EvaluationError("nonfinite_json")
    return result


def invalid_json():
    raise EvaluationError('nonfinite_json')


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise EvaluationError('invalid_number')
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise EvaluationError('invalid_number') from exc
    if not result.is_finite():
        raise EvaluationError('invalid_number')
    return result


def pointer(value, path):
    """Strict RFC6901 lookup; no recursive/wildcard access or negative indexing."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise EvaluationError('invalid_pointer')
    for token in path[1:].split('/'):
        if any(token[i + 1:i + 2] not in ('0', '1') for i, c in enumerate(token) if c == '~'):
            raise EvaluationError('invalid_pointer')
        key = token.replace('~1', '/').replace('~0', '~')
        try:
            if isinstance(value, list):
                if not key.isascii() or not key.isdigit() or (len(key) > 1 and key[0] == '0'):
                    raise EvaluationError('missing_value')
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise EvaluationError('missing_value')
        except (KeyError, IndexError, ValueError) as exc:
            raise EvaluationError('missing_value') from exc
    return value


def strict_equal(left, right):
    # JSON booleans must not compare equal to numeric 0/1.
    if type(left) is not type(right):
        if type(left) in (int, float) and type(right) in (int, float):
            return number(left) == number(right)
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(strict_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(strict_equal(a, b) for a, b in zip(left, right))
    return left == right


def assertion_passes(report, check):
    if not isinstance(check, dict) or set(check) - {'path', 'equals', 'number', 'tolerance'}:
        raise EvaluationError('invalid_assertion')
    if ('equals' in check) == ('number' in check):
        raise EvaluationError('invalid_assertion')
    actual = pointer(report, check.get('path'))
    if 'equals' in check:
        if 'tolerance' in check:
            raise EvaluationError('invalid_assertion')
        return strict_equal(actual, check['equals'])
    tolerance = number(check.get('tolerance', 0))
    if tolerance < 0:
        raise EvaluationError('invalid_tolerance')
    return abs(number(actual) - number(check['number'])) <= tolerance


def evaluate_case(report, case):
    if not isinstance(report, dict) or not isinstance(case, dict):
        raise EvaluationError('invalid_case')
    if set(case) - {'id', 'artifact', 'assertions', 'pins', 'max_cost_usd', 'provider_cost_usd', 'cost_tolerance_usd'}:
        raise EvaluationError('invalid_case')
    case_id = case.get('id')
    if not isinstance(case_id, str) or not case_id or len(case_id) > 128 or not all(c.isalnum() or c in '-_.' for c in case_id):
        raise EvaluationError('invalid_case_id')
    assertions = case.get('assertions')
    if not isinstance(assertions, list) or not assertions or len(assertions) > 1000:
        raise EvaluationError('assertions_required')
    pins = case.get('pins', {})
    if not isinstance(pins, dict):
        raise EvaluationError('invalid_pins')
    failures = []
    if report.get('status') != 'completed':
        failures.append('run_not_completed')
    for index, check in enumerate(assertions):
        try:
            passed = assertion_passes(report, check)
        except EvaluationError as exc:
            failures.append(f'assertion_{index}:{exc}')
        else:
            if not passed:
                failures.append(f'assertion_{index}:mismatch')
    for index, (path, expected) in enumerate(pins.items()):
        try:
            matched = strict_equal(pointer(report, path), expected)
        except EvaluationError:
            matched = False
        if not matched:
            failures.append(f'pin_{index}:mismatch')
    cost = None
    try:
        cost = number(report['cost_usd'])
        if cost < 0:
            raise EvaluationError('invalid_cost')
    except (KeyError, EvaluationError):
        failures.append('cost_unknown')
        cost = None
    if 'max_cost_usd' in case:
        ceiling = number(case['max_cost_usd'])
        if ceiling < 0:
            raise EvaluationError('invalid_cost_ceiling')
        if cost is not None and cost > ceiling:
            failures.append('cost_exceeded')
    reconciliation = 'not_supplied'
    if 'provider_cost_usd' in case:
        provider_cost = number(case['provider_cost_usd'])
        tolerance = number(case.get('cost_tolerance_usd', 0))
        if provider_cost < 0 or tolerance < 0:
            raise EvaluationError('invalid_provider_cost')
        reconciliation = 'matched' if cost is not None and abs(cost - provider_cost) <= tolerance else 'mismatch'
        if reconciliation == 'mismatch':
            failures.append('provider_cost_mismatch')
    elif 'cost_tolerance_usd' in case:
        raise EvaluationError('provider_cost_required')
    return {'id': case_id, 'passed': not failures, 'failures': failures,
            'reported_cost_usd': str(cost) if cost is not None else None,
            'provider_cost_check': reconciliation}


def evaluate_dataset(spec, root: Path):
    if not isinstance(spec, dict) or set(spec) != {'schema_version', 'dataset_id', 'cases'} or type(spec['schema_version']) is not int or spec['schema_version'] != 1:
        raise EvaluationError('invalid_dataset')
    cases = spec['cases']
    if not isinstance(cases, list) or not cases or len(cases) > 1000:
        raise EvaluationError('invalid_dataset')
    results, identities = [], set()
    root = root.resolve(strict=True)
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get('artifact'), str):
            raise EvaluationError('invalid_case')
        relative = Path(case['artifact'])
        if relative.is_absolute() or '..' in relative.parts:
            raise EvaluationError('unsafe_artifact_path')
        artifact = (root / relative).resolve(strict=True)
        if not artifact.is_relative_to(root) or not artifact.is_file():
            raise EvaluationError('unsafe_artifact_path')
        result = evaluate_case(read_json(artifact), case)
        if result['id'] in identities:
            raise EvaluationError('duplicate_case_id')
        identities.add(result['id'])
        result['artifact_sha256'] = hashlib.sha256(artifact.read_bytes()).hexdigest()
        results.append(result)
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, allow_nan=False).encode()).hexdigest()
    costs = [r['reported_cost_usd'] for r in results]
    return {'schema_version': 1, 'dataset_sha256': digest, 'passed': all(r['passed'] for r in results),
            'case_count': len(results), 'passed_count': sum(r['passed'] for r in results),
            'total_reported_cost_usd': str(sum((number(c) for c in costs), Decimal(0))) if all(c is not None for c in costs) else None,
            'results': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', type=Path)
    parser.add_argument('--artifacts', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = evaluate_dataset(read_json(args.dataset), args.artifacts)
    except (EvaluationError, OSError):
        print(json.dumps({'passed': False, 'error': 'evaluation_input_invalid'}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
