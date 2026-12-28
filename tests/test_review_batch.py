import copy
import unittest

from agent_hub.review_batch import validate_batch


class ReviewBatchValidationTests(unittest.TestCase):
    def test_empty_pair_returns_original_answers(self):
        answers = []
        result = validate_batch([], answers)
        self.assertIs(result, answers)

    def test_valid_batch_out_of_order_with_extra_pending_fields_and_no_mutation(self):
        pending = [
            {'key': 'item-1', 'mustConfirm': True, 'title': 'A', 'meta': {'x': 1}},
            {'key': 'item-2', 'mustConfirm': False, 'extra': [1, 2, 3]},
            {'key': 'item-3', 'mustConfirm': False},
        ]
        answers = [
            {
                'key': 'item-2',
                'decision': 'observe',
                'summary': '已核对编号123456和版本v1.2',
                'question': '',
            },
            {
                'key': 'item-1',
                'decision': 'confirm',
                'summary': 'a' * 100,
                'question': ('q' * 64) + '?',
            },
            {
                'key': 'item-3',
                'decision': 'confirm',
                'summary': 'x',
                'question': '需要确认吗？',
            },
        ]
        pending_before = copy.deepcopy(pending)
        answers_before = copy.deepcopy(answers)

        result = validate_batch(pending, answers)

        self.assertIs(result, answers)
        self.assertEqual(pending, pending_before)
        self.assertEqual(answers, answers_before)

    def test_invalid_container_and_pending_items(self):
        cases = [
            (None, []),
            ((), []),
            ({}, []),
            ([], None),
            ([], ()),
            (['not-a-dict'], []),
            ([{'mustConfirm': False}], []),
            ([{'key': '', 'mustConfirm': False}], []),
            ([{'key': '   ', 'mustConfirm': False}], []),
            ([{'key': 123, 'mustConfirm': False}], []),
            ([{'key': ['k'], 'mustConfirm': False}], []),
            ([{'key': 'k1'}], []),
            ([{'key': 'k1', 'mustConfirm': 1}], []),
            ([{'key': 'k1', 'mustConfirm': 0}], []),
            ([{'key': 'k1', 'mustConfirm': 'true'}], []),
            ([{'key': 'k1', 'mustConfirm': None}], []),
            (
                [{'key': 'k1', 'mustConfirm': False}, {'key': 'k1', 'mustConfirm': True}],
                [
                    {'key': 'k1', 'decision': 'confirm', 'summary': 'ok', 'question': 'ok?'},
                ],
            ),
        ]
        for pending, answers in cases:
            with self.subTest(pending=pending, answers=answers):
                with self.assertRaises(ValueError):
                    validate_batch(pending, answers)

    def test_invalid_answer_shape_and_key_correspondence(self):
        pending = [
            {'key': 'k1', 'mustConfirm': False},
            {'key': 'k2', 'mustConfirm': False},
        ]
        base_1 = {'key': 'k1', 'decision': 'observe', 'summary': 'ok', 'question': ''}
        base_2 = {'key': 'k2', 'decision': 'observe', 'summary': 'ok', 'question': ''}

        cases = [
            ['not-a-dict'],
            [{**base_1, 'extra': 1}, base_2],
            [{'key': 'k1', 'decision': 'observe', 'summary': 'ok'}, base_2],
            [base_1],
            [base_1, base_1],
            [base_1, {**base_2, 'key': 'k3'}],
            [base_1, {**base_2, 'key': ['k2']}],
            [base_1, base_2, {**base_2, 'key': 'k3'}],
        ]
        for answers in cases:
            with self.subTest(answers=answers):
                with self.assertRaises(ValueError):
                    validate_batch(pending, answers)

    def test_decision_and_must_confirm_rules(self):
        pending_req = [{'key': 'k1', 'mustConfirm': True}]
        pending_opt = [{'key': 'k1', 'mustConfirm': False}]

        cases = [
            (pending_req, [{'key': 'k1', 'decision': 'observe', 'summary': 'ok', 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': 'skip', 'summary': 'ok', 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': None, 'summary': 'ok', 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': ['confirm'], 'summary': 'ok', 'question': '?'}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': 'ok', 'question': '?'}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': 'ok', 'question': ' '}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': 'ok', 'question': None}]),
            (pending_opt, [{'key': 'k1', 'decision': 'confirm', 'summary': 'ok', 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': 'confirm', 'summary': 'ok', 'question': '无问号'}]),
            (pending_opt, [{'key': 'k1', 'decision': 'confirm', 'summary': 'ok', 'question': 'q' * 65 + '?'}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': '', 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': 's' * 101, 'question': ''}]),
            (pending_opt, [{'key': 'k1', 'decision': 'observe', 'summary': 123, 'question': ''}]),
        ]
        for pending, answers in cases:
            with self.subTest(pending=pending, answers=answers):
                with self.assertRaises(ValueError):
                    validate_batch(pending, answers)

    def test_text_hygiene_rejections(self):
        pending = [{'key': 'k1', 'mustConfirm': False}]
        bad_texts = [
            ' leading',
            'trailing ',
            '\u3000全角空格',
            'has\nnewline',
            'has\ttab',
            'has\x00null',
            'has\x7fdel',
            'see https://example.com',
            'see http://a.b',
            '访问www.example.com',
            '访问example.com查看',
            '联系mailto:test',
            'ping @user',
            'tag <script>',
            'arrow > here',
            'code `x`',
            'num 1234567',
            'phone 13800138000',
            'fullwidth １２３４５６７',
        ]
        for bad in bad_texts:
            with self.subTest(field='summary', text=bad):
                with self.assertRaises(ValueError):
                    validate_batch(
                        pending,
                        [{'key': 'k1', 'decision': 'observe', 'summary': bad, 'question': ''}],
                    )
            q = 'trailing? ' if bad == 'trailing ' else (bad if bad.endswith(('?', '？')) else bad + '?')
            with self.subTest(field='question', text=q):
                with self.assertRaises(ValueError):
                    validate_batch(
                        pending,
                        [{'key': 'k1', 'decision': 'confirm', 'summary': 'ok', 'question': q}],
                    )


if __name__ == '__main__':
    unittest.main()
