import json
import tempfile
import unittest
from pathlib import Path

from rasbot.precision.benchmark.design import semantic_points
from rasbot.precision.benchmark.catalog import independent_points
from rasbot.precision.benchmark.rubric import SCHEMA


def spec(name, kind, **fields):
    if kind in ('tensor', 'tensors'):
        fields['dtypes'] = dict(values=['fp32'])
    return dict(name=name, type=kind, required=True, **fields)


def tensor(name, *shape):
    return dict(name=name, dtype='fp32', shape=list(shape))


def attr(name, value):
    return dict(name=name, dtype='bool' if type(value) is bool else 'int', range_values=value)


class StructuralTests(unittest.TestCase):
    def check(self, slug, signature, scored_rows):
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / slug
            path = task / SCHEMA
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(aclnn_name=slug.split('-')[-1], inputs=signature)))
            rules = independent_points(task)
            self.assertEqual(len(rules), 2)
            for inputs, expected in scored_rows:
                with self.subTest(inputs=inputs):
                    levels = semantic_points(dict(inputs=inputs), {}, rules)
                    self.assertEqual([key for key, level in levels.items() if level == 2], expected)
            path.write_text(json.dumps(dict(aclnn_name=slug.split('-')[-1], inputs=signature[:-1])))
            self.assertEqual(independent_points(task), [])

    def test_broadcast_requires_actual_expansion_across_all_operands(self):
        for slug, names in [
            ('ops-nn-v910-aclnnL1Loss', ('self', 'target')),
            ('ops-math-v900-aclnnAddcmul', ('self', 'tensor1', 'tensor2')),
            ('ops-math-v900-aclnnAddcdiv', ('self', 'tensor1', 'tensor2')),
        ]:
            signature = [spec(name, 'tensor', shapes=dict(dim_numbers=dict(values=[1, 2])))
                         for name in names]
            cases = [
                ([(7,), (7,)], ['same_shape']),
                ([(7,), (1, 7)], []),
                ([(7,), (3, 7)], ['broadcast']),
                ([(3, 1), (1, 7)], ['broadcast']),
                ([(3, 7), (2, 7)], []),
            ]
            rows = []
            for shapes, expected in cases:
                if len(names) == 3:
                    shapes = [shapes[0], *shapes]
                rows.append(([tensor(name, *shape) for name, shape in zip(names, shapes)], expected))
            if len(names) == 3:
                rows.append(([tensor('self', 1, 7), tensor('tensor1', 3, 7), tensor('tensor2', 2, 7)], []))
            with self.subTest(slug=slug):
                self.check(slug, signature, rows)

    def test_scan_resolves_negative_axes_and_checks_interface(self):
        shape = dict(dim_numbers=dict(values=[1, 2]))
        dim = spec('dim', 'attr', dtypes=dict(values=['int']), ranges=dict(valid=dict(values=[-1, 0])))
        rows = [([tensor('self', 2, 3), attr('dim', value)], expected)
                for value, expected in [(-1, ['last_axis']), (0, ['nonlast_axis']), (1, []), (False, [])]]
        rows.append(([tensor('self', 256), attr('dim', 0)], ['last_axis']))
        rows.append(([tensor('self', 2, 1), attr('dim', -1)], []))
        for slug in ('ops-math-v910-aclnnCumsum', 'ops-math-v900-aclnnCummax'):
            self.check(slug, [spec('self','tensor', shapes=shape), dim], rows)

    def test_concat_checks_other_axes_and_declared_count(self):
        signature = [spec('self', 'tensors', shapes=dict(dim_numbers=dict(values=[2])), tuple_numbers=dict(values=[2])),
                     spec('dim', 'attr', dtypes=dict(values=['int']), ranges=dict(valid=dict(values=[0])))]
        rows = [([[tensor('self', 2, 3), tensor('self', *shape)], attr('dim', 0)], expected)
                for shape, expected in [((2, 3), ['equal_extents']), ((5, 3), ['unequal_extents']), ((5, 4), [])]]
        rows.append(([[tensor('self', 2, 3)], attr('dim', 0)], []))
        self.check('ops-math-v900-aclnnCat', signature, rows)

    def test_reduction_requires_distinct_valid_axes(self):
        signature = [spec('self', 'tensor', shapes=dict(dim_numbers=dict(values=[2]))),
                     spec('dims', 'attrs', dtypes=dict(values=['int64_t']), ranges=dict(valid=dict(values=[[-2,1]]))),
                     spec('keepdim', 'attr', dtypes=dict(values=['bool']), ranges=dict(valid=dict(values=[True,False])))]
        rows = [([tensor('self', 1, 4), [attr('dims', d) for d in axes], attr('keepdim', keep)], expected)
                for axes, keep, expected in [([-1], True, ['keep_dimensions']), ([1], False, ['remove_dimensions']),
                                             ([1,-1], True, []), ([0], True, []), ([1], 1, [])]]
        self.check('ops-math-v910-aclnnReduceSum', signature, rows)

    def test_pool_requires_downsampling_in_three_spatial_dimensions(self):
        signature = [spec('input', 'tensor', shapes=dict(dim_numbers=dict(values=[4,5]))),
                     spec('outputSize', 'attrs', dtypes=dict(values=['int']), tuple_numbers=dict(values=[3]),
                          ranges=dict(valid=dict(values=[[2,10]])))]
        rows = [([tensor('input', 1, 8, 8, 8), [attr('outputSize', n) for n in sizes]], expected)
                for sizes, expected in [([4,4,4], ['even_bins']), ([3,4,4], ['uneven_bins']),
                                        ([8,8,8], []), ([9,4,4], []), ([1,4,4], []), ([4,4], [])]]
        self.check('ops-nn-v910-aclnnAdaptiveAvgPool3d', signature, rows)
