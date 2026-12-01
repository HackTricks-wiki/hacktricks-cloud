import os
import tempfile
import unittest
from unittest.mock import patch

import translator


class CodeBlockPreservationTests(unittest.TestCase):
    def translate(self, source, translate_prose=None):
        with tempfile.TemporaryDirectory() as directory:
            origin = os.path.join(directory, 'source.md')
            target = os.path.join(directory, 'translated.md')
            with open(origin, 'w', encoding='utf-8', newline='') as stream:
                stream.write(source)
            with patch.object(translator, 'reportTokens', side_effect=lambda text, _model: len(text)):
                with patch.object(translator, 'translate_text', side_effect=translate_prose or
                                  (lambda _language, text, *_args, **_kwargs: text.replace('English prose', 'French prose'))):
                    translator.translate_file('French', origin, target, 'test-model', None)
            with open(target, encoding='utf-8', newline='') as stream:
                return stream.read()

    def test_preserves_python_indentation_and_blank_lines(self):
        code = '```python\ndef example():\n    if True:\n        return 1\n\n    return 0\n```'
        result = self.translate('# English prose\n\n'+code+'\n\nEnglish prose\n')
        self.assertIn('French prose\n\n', result)
        self.assertEqual(translator.fenced_code_blocks(result), [code])

    def test_inner_indented_backticks_stay_inside_the_original_block(self):
        code = '```python\nexample = """\n    ```markdown\n    example\n    ```\n"""\n```'
        result = self.translate('# English prose\n\n'+code+'\n')
        self.assertEqual(translator.fenced_code_blocks(result), [code])

    def test_tilde_quote_and_indented_fences_are_not_sent_to_the_model(self):
        source = ('# English prose\n\n~~~yaml\nparent:\n  child: value\n~~~\n\n'
                  '> ```python\n> if True:\n>     print("example")\n> ```\n\n'
                  '  ```json\n  {\n    "key": "value"\n  }\n  ```\n')
        sent = []

        def prose(_language, text, *_args, **_kwargs):
            sent.append(text)
            return text.replace('English prose', 'French prose')

        result = self.translate(source, prose)
        self.assertEqual(translator.fenced_code_blocks(result), translator.fenced_code_blocks(source))
        self.assertFalse(any('child: value' in text or 'print(' in text or '"key"' in text for text in sent))

    def test_code_is_not_split_at_the_prose_token_limit(self):
        code = '```python\n'+''.join('    example = 1\n' for _ in range(20))+'```\n'
        with patch.object(translator, 'MAX_TOKENS', 3):
            with patch.object(translator, 'reportTokens', side_effect=lambda text, _model: len(text)):
                chunks = translator.split_text(code, 'test-model')
        self.assertEqual(chunks, [code])

    def test_code_keeps_original_line_endings_and_is_never_sent_to_translation(self):
        fence = '```text\r\nlibrary sample\r\n```\r\n'
        indented = '    Indented library sample\r\n    ~~~text\r\n    A literal fence'
        source = 'English prose\r\n\r\n' + fence + '\r\nEnglish prose\n\n' + indented
        captured = []

        def prose(_language, text, *_args, **_kwargs):
            captured.append(text)
            return text.replace('English prose', 'French prose').strip()

        localized = self.translate(source, prose)
        self.assertEqual(localized, source.replace('English prose', 'French prose'))
        self.assertEqual(translator.protected_code_blocks(localized), [fence, indented])
        self.assertFalse(any('library sample' in text for text in captured))

    def test_formal_grammar_keeps_literals_and_line_endings_when_prose_is_translated(self):
        grammar = '\\\r\n'.join((
            '**Expression** = left and right / left or right',
            r"**Operator** = '=' / '\~='",
            '**Left** = ( symbol )',
            '**Right** = argument / item',
        )) + '\\\r\n'
        fenced = '~~~text\r\n' + grammar + '~~~\r\n'
        source = 'English prose\r\n\r\n' + grammar + 'English prose.\r\n\r\n' + fenced
        sent = []

        def prose(_language, text, *_args, **_kwargs):
            sent.append(text)
            return text.replace('English prose', 'French prose').strip()

        localized = self.translate(source, prose)
        self.assertEqual(localized, source.replace('English prose', 'French prose'))
        self.assertEqual(len(sent), 2)
        self.assertTrue(all('Expression' not in chunk for chunk in sent))
        self.assertEqual(self.translate(grammar, prose), grammar)
        self.assertEqual(len(sent), 2)
        changed = localized.replace('( symbol )', '( renamed )', 1)
        self.assertEqual(translator.check_page_structure(source, changed, 'fr')[1],
                         ['changed formal grammar notation'])

    def test_standalone_html_pre_is_kept_out_of_translation_requests(self):
        code = '<pre data-example="a > b"><code>\nLibrary illustration &amp; notation\n</code></pre>\r\n'
        source = 'English prose\n\n' + code + '\r\nEnglish prose\n'
        sent = []

        def prose(_language, text, *_args, **_kwargs):
            sent.append(text)
            return text.replace('English prose', 'French prose').strip()

        result = self.translate(source, prose)
        self.assertEqual(result, source.replace('English prose', 'French prose'))
        self.assertEqual(translator.protected_code_blocks(result), [code])
        self.assertFalse(any('Library illustration' in text for text in sent))

    def test_inline_html_code_is_masked_while_its_tooltip_and_prose_translate(self):
        source = (
            'English prose <code title="Library command">catalog &amp; shelf</code>.\n\n'
            '## References\n\n- [1] [Library guide](https://example.org/guide)\n'
        )
        sent = []

        def prose(_language, text, *_args, **_kwargs):
            sent.append(text)
            return (text.replace('English prose', 'French prose')
                    .replace('Library command', 'Commande de la bibliothèque')
                    .replace('Library guide', 'Guide de la bibliothèque').strip())

        result = self.translate(source, prose)
        self.assertEqual(len(sent), 1)
        self.assertNotIn('catalog &amp; shelf', sent[0])
        self.assertIn('<code title="Library command">__HTC_STRUCT_0000__</code>', sent[0])
        self.assertIn('- [1] [Library guide]', sent[0])
        self.assertIn('<code title="Commande de la bibliothèque">catalog &amp; shelf</code>', result)
        self.assertIn('- [1] [Guide de la bibliothèque](https://example.org/guide)', result)

    def test_inline_html_code_falls_back_to_prose_when_model_drops_the_marker(self):
        source = 'English prose <code>catalog</code> English prose.\n'
        sent = []

        def prose(_language, text, *_args, **_kwargs):
            sent.append(text)
            return text.replace('English prose', 'French prose').replace('__HTC_STRUCT_0000__', '').strip()

        result = self.translate(source, prose)
        self.assertGreater(len(sent), 1)
        self.assertFalse(any('catalog' in text for text in sent))
        self.assertEqual(result, source.replace('English prose', 'French prose'))

    def test_stripped_model_output_preserves_html_code_separators(self):
        source = ('# English prose\n\n<details>\n\n<summary>English prose</summary>\n\n'
                  '```python\nexample = 1\n```\n\n</details>\n\nEnglish prose\n')

        def stripped(_language, text, *_args, **_kwargs):
            return text.replace('English prose', 'French prose').strip()

        result = self.translate(source, stripped)
        expected = source.replace('English prose', 'French prose').replace(
            '# French prose', '# <span class="translation-source-anchor" id="english-prose"></span>French prose', 1
        )
        self.assertEqual(result, expected)

    def test_nested_list_code_preserves_its_list_indentation(self):
        code = '    ```python\n    def example():\n        return 1\n    ```'
        source = '1. English prose\n\n'+code+'\n\n2. English prose\n'
        result = self.translate(source)
        self.assertEqual(translator.fenced_code_blocks(result), [code])
        self.assertIn('2. French prose', result)

    def test_fence_on_list_marker_keeps_code_and_translates_following_prose(self):
        code = "- ```text\n  Literal sample\n  ```"
        source = code + "\n\nEnglish prose after the sample.\n"
        payloads = []

        def prose(_language, text, *_args, **_kwargs):
            payloads.append(text)
            return text.replace("English prose", "French prose")

        self.assertEqual(translator.fenced_code_blocks(source), [code])
        result = self.translate(source, prose)
        self.assertIn("French prose after the sample.", result)
        self.assertEqual(translator.fenced_code_blocks(result), [code])
        self.assertTrue(payloads)
        self.assertTrue(all("Literal sample" not in text for text in payloads))

    def test_longer_outer_fence_keeps_inner_fences_literal(self):
        code = '````markdown\n```python\n    example = 1\n```\n````'
        self.assertEqual(translator.fenced_code_blocks(self.translate('# English prose\n'+code+'\n')), [code])

    def test_added_code_is_rejected_before_publication(self):
        def added_code(_language, text, *_args, **_kwargs):
            return text+'\n```python\nexample = 1\n```\n'

        with self.assertRaisesRegex(RuntimeError, 'changed fenced code blocks'):
            self.translate('# English prose\n', added_code)


if __name__ == '__main__':
    unittest.main()
