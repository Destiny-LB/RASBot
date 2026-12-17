"""Reduce native ATK tensors to small input facts on the queue host."""
import json
from pathlib import Path
import sys


def input_facts(torch, x):
    if x.is_complex() or not x.numel():
        return {}
    dtype = str(x.dtype).removeprefix('torch.')
    dtype = {'float16':'fp16', 'bfloat16':'bf16', 'float32':'fp32', 'float64':'fp64'}.get(dtype, dtype)
    facts = dict(dtype=dtype, shape=list(x.shape))
    minimum, maximum = torch.aminmax(x)
    if minimum.isfinite() and maximum.isfinite():
        facts.update(min=minimum.item(), max=maximum.item(), zero=bool((x == 0).any()))
    if torch.is_floating_point(x):
        facts['near_zero'] = bool(((x.abs() > 0) & (x.abs() <= 1/64)).any())
        facts['near_pole'] = bool(((x > -1) & (x <= -1 + 1/64)).any())
    return facts


def summarize(root, mode):
    try:
        import torch
    except ImportError:
        return {}
    result = {}
    for backend in ('npu_0', 'pyaclnn_0'):
        for file in root.glob(f'*/output/{backend}/*/*/output_0.pt'):
            if not file.parent.name.isdecimal() or not file.resolve().is_relative_to(root.resolve()):
                continue
            case = str(int(file.parent.name))
            if case in result:
                result[case] = {}
                continue
            result[case] = {}
            try:
                output = torch.load(file, map_location='cpu', weights_only=True)
                summary = dict(count=output.numel(), inputs={})
                if not output.is_complex() and output.numel():
                    lo, hi = torch.aminmax(output)
                    if lo.isfinite() and hi.isfinite():
                        summary.update(min=lo.item(), max=hi.item())
                names = ('self','index','src') if mode == 'scatter' else ('input',)
                for i, name in enumerate(names):
                    source = file.with_name(f'input_{i}.pt')
                    if source.is_file() and source.resolve().is_relative_to(root.resolve()):
                        x = torch.load(source, map_location='cpu', weights_only=True)
                        summary['inputs'][name] = input_facts(torch, x)
                        if (mode == 'scatter' and name == 'index' and x.ndim == output.ndim
                                and x.dtype in (torch.int32, torch.int64)):
                            collisions, repeated = {}, {}
                            for axis, width in enumerate(output.shape):
                                if x.shape[axis] < 2 or any(n > output.shape[k] for k, n in enumerate(x.shape) if k != axis):
                                    continue
                                deep = width >= 4096 and x.shape[axis] >= 32
                                if x.shape[axis] > width and not deep:
                                    repeated[str(axis)] = True
                                    continue
                                indices = x.movedim(axis, -1).sort(dim=-1).values
                                repeated[str(axis)] = bool((indices[..., 1:] == indices[..., :-1]).any())
                                if deep:
                                    collisions[str(axis)] = bool((indices[..., 31:] == indices[..., :-31]).any())
                            summary['inputs'][name]['deep_collision'] = collisions
                            summary['inputs'][name]['repeated'] = repeated
                        if mode == 'log1p' and x.numel() and x.shape == output.shape:
                            tail = x.numel() % max(1, 32 // x.element_size())
                            if tail:
                                expected = torch.log1p(x.reshape(-1)[-tail:].double())
                                finite = expected[expected.isfinite()]
                                if finite.numel():
                                    summary['tail_signal'] = finite.abs().max().item()
                result[case]['0'] = summary
            except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
                continue
    return result


if __name__ == '__main__':
    print(json.dumps(summarize(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else 'input')))
