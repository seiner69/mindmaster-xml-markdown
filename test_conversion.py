"""Synthetic fixtures only. Tests never open a desktop application."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

import mindmaster_convert as converter


def node(text='root', children=None):
    return {'text': text, 'children': [] if children is None else children}


def pages(roots=None):
    return [{'name': '示例页', 'roots': [node()] if roots is None else roots}]


def topic(sid='1', text='Root', kind='MainIdea', parent='', children=''):
    return (f'<Shape ID="{sid}" Type="{kind}"><Text><TextBlock><Text>'
            f'<pp><tp>{text}</tp></pp></Text></TextBlock></Text><LevelData>'
            f'<Super V="{parent}"/><SubLevel V="{children}"/>'
            '</LevelData></Shape>')


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xml-outline-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def archive(self, page=None, extra=None, document=None):
        target = self.root / 'input.emmx'
        data = {
            'document.xml': document or '<Document><Properties><Pages V="page"/></Properties></Document>',
            'page/page.xml': page if page is not None else '<Page Name="示例页">' + topic() + '</Page>',
        }
        data.update(extra or {})
        with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, content in data.items():
                archive.writestr(name, content)
        return target

    def test_synthetic_round_trip(self):
        original = converter.read_markdown('# 合成课程\n## 起点\n- 练习一\n  - 检查\n## 终点\n')
        target = self.root / 'generated.emmx'
        converter.write_emmx(target, original)
        actual, messages = converter.read_emmx(target)
        self.assertEqual(actual, original)
        self.assertEqual(converter.read_markdown(converter.write_markdown(actual)), original)
        self.assertTrue(messages)
        self.assertEqual(converter.count(actual), 5)

    def test_unicode_whitespace_empty_and_special_labels(self):
        labels = ['', '  前后  ', '\u00a0空格', '第一行\n第二行', '回车\r保留',
                  '<br> & &#32;', '\\ # * ** [链接](url) '+chr(96)+'代码'+chr(96),
                  'A\tB', '中文🙂', '\u2028分隔', '\u0085分隔', '\u2029分隔',
                  '~~文字~~', '&#133; 原文', '<!-- mm-empty -->']
        original = pages([node(text) for text in labels])
        self.assertEqual(converter.read_markdown(converter.write_markdown(original)), original)
        target = self.root / 'labels.emmx'
        converter.write_emmx(target, original)
        self.assertEqual(converter.read_emmx(target)[0], original)

    def test_page_name_unicode_separators_and_literal_entities(self):
        original = pages()
        original[0]['name'] = '\u0085\u2028\u2029 -- &#133;'
        self.assertEqual(converter.read_markdown(converter.write_markdown(original)), original)
        self.assertEqual(converter.decode_label('&#x85;'), '\u0085')
        self.assertEqual(converter.decode_label('&#133;'), '\u0085')
        self.assertEqual(converter.encode_label('~~text~~'), '\\~\\~text\\~\\~')

    def test_markdown_list_marker_labels_are_escaped(self):
        for label in ['---', '1. item', '+ item', '[x] task', 'https://example.invalid']:
            with self.subTest(label=label):
                encoded = converter.encode_label(label)
                self.assertEqual(converter.decode_label(encoded), label)
                self.assertIn('\\', encoded)
        with self.assertRaises(ValueError):
            converter.decode_label('&#9999999999999999999999999;')

    def test_entities_are_decoded_only_once(self):
        self.assertEqual(converter.decode_label('&#38;lt;'), '&lt;')
        self.assertEqual(converter.decode_label('&#38;#133;'), '&#133;')
        self.assertEqual(converter.decode_label('&amp;lt;'), '&lt;')
        self.assertEqual(converter.decode_label('&#133'), '&#133')

    def test_named_entities_require_a_complete_match(self):
        for literal in ('&copywriter;', '&notebook;', '&timesheet;', '&notit;', '&copy'):
            with self.subTest(literal=literal):
                self.assertEqual(converter.decode_label(literal), literal)
        self.assertEqual(converter.decode_label('&copy;&notin;&NotEqualTilde;'), '©∉≂\u0338')
        self.assertEqual(converter.decode_label('&amp;copy;'), '&copy;')

    def test_unknown_entity_names_survive_file_round_trip(self):
        source = self.root / 'outline.md'
        archive = self.root / 'outline.emmx'
        returned = self.root / 'returned.md'
        source.write_text('# A&copywriter; &amp; B\n- &notebook; &notin; C\n', encoding='utf-8')
        converter.convert(source, archive)
        converter.convert(archive, returned)
        actual = converter.read_markdown(returned.read_text(encoding='utf-8'))
        self.assertEqual(actual[0]['roots'], [node('A&copywriter; & B', [node('&notebook; ∉ C')])])

    def test_multiple_pages_and_duplicate_topic_labels(self):
        original = pages([node('same'), node('same')])
        original[0]['name'] = '第一 -- 页'
        original.append({'name': '第二页\n名字', 'roots': [node('end')]})
        self.assertEqual(converter.read_markdown(converter.write_markdown(original)), original)
        target = self.root / 'pages.emmx'
        converter.write_emmx(target, original)
        self.assertEqual(converter.read_emmx(target)[0], original)

    def test_deep_outline_beyond_six_headings(self):
        root = node('1')
        current = root
        for depth in range(2, 11):
            current['children'] = [node(str(depth))]
            current = current['children'][0]
        original = pages([root])
        self.assertEqual(converter.read_markdown(converter.write_markdown(original)), original)

    def test_declared_child_order_not_shape_order(self):
        xml = '<Page>' + topic('3', 'B', 'SubTopic', '1') + topic('1', children='2;3') + topic('2', 'A', 'MainTopic', '1') + '</Page>'
        result, _ = converter.read_emmx(self.archive(xml))
        self.assertEqual([n['text'] for n in result[0]['roots'][0]['children']], ['A', 'B'])

    def test_heading_and_list_parents(self):
        result = converter.read_markdown('# Root\n## A\n- x\n  - y\n- z\n## B\n1. q\n')
        children = result[0]['roots'][0]['children']
        self.assertEqual([n['text'] for n in children], ['A', 'B'])
        self.assertEqual([n['text'] for n in children[0]['children']], ['x', 'z'])
        self.assertEqual(children[0]['children'][0]['children'][0]['text'], 'y')

    def test_unsupported_markdown_produces_no_output(self):
        for text in ['# Title\nprose', '|' + ' a | b |', '> quote', chr(96)*3+'\ncode',
                     '<div>HTML</div>', '  - orphan']:
            with self.subTest(text=text):
                source, target = self.root / 'source.md', self.root / 'target.emmx'
                source.write_text(text, encoding='utf-8')
                with self.assertRaises(ValueError):
                    converter.convert(source, target)
                self.assertFalse(target.exists())

    def test_existing_output_unchanged(self):
        source, target = self.root / 'source.md', self.root / 'target.emmx'
        source.write_text('# Input', encoding='utf-8')
        target.write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            converter.convert(source, target)
        self.assertEqual(target.read_bytes(), b'existing')

    def test_racing_output_is_not_overwritten(self):
        source, target = self.root / 'source.md', self.root / 'target.emmx'
        source.write_text('# Input', encoding='utf-8')
        real_link = os.link
        def racing_link(temp, destination):
            target.write_bytes(b'concurrent writer')
            real_link(temp, destination)
        with patch.object(converter.os, 'link', side_effect=racing_link):
            with self.assertRaises(FileExistsError):
                converter.convert(source, target)
        self.assertEqual(target.read_bytes(), b'concurrent writer')
        self.assertEqual(list(self.root.glob('.mindmaster-*')), [])

    def test_hard_link_failure_fails_closed(self):
        source, target = self.root / 'source.md', self.root / 'target.emmx'
        source.write_text('# Input', encoding='utf-8')
        with patch.object(converter.os, 'link', side_effect=OSError('not supported')):
            with self.assertRaises(OSError):
                converter.convert(source, target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob('.mindmaster-*')), [])

    def test_conversion_preserves_source_bytes(self):
        source, target = self.root / 'source.md', self.root / 'target.emmx'
        source.write_text('# Input\n## Second', encoding='utf-8')
        before = source.read_bytes()
        result = converter.convert(source, target)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(result['topics'], 2)
        restored = self.root / 'returned.md'
        converter.convert(target, restored)
        self.assertEqual(converter.read_markdown(restored.read_text(encoding='utf-8')),
                         converter.read_markdown(source.read_text(encoding='utf-8'), 'source'))

    def test_same_input_output_rejected(self):
        source = self.root / 'source.md'
        source.write_text('# Input', encoding='utf-8')
        with self.assertRaises(ValueError):
            converter.convert(source, source)

    def test_all_binary_formats_rejected_even_with_xml(self):
        for member in ['mmpage/page.bin', 'MMPAGE/PAGE.BIN', 'mm.bkiwi', 'extra/mm.bkiwi']:
            with self.subTest(member=member):
                with self.assertRaisesRegex(ValueError, 'binary'):
                    converter.read_emmx(self.archive(extra={member: b'synthetic'}))

    def test_dtd_entities_and_utf16_utf32_rejected(self):
        xml = '<!DOCTYPE Page [<!ENTITY x "expanded">]><Page>&x;</Page>'
        for data in [xml.encode(), xml.encode('utf-16'), xml.encode('utf-32'),
                     b'<?xml version="1.0" encoding="UTF-16"?><Page/>']:
            with self.subTest(data=data[:16]):
                with self.assertRaises((ValueError, UnicodeError)):
                    converter.xml_read(data)

    def test_utf8_bom_is_supported(self):
        self.assertEqual(converter.xml_read(b'\xef\xbb\xbf<Page/>').tag, 'Page')

    def test_duplicate_zip_members_rejected(self):
        target = self.archive()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            with zipfile.ZipFile(target, 'a') as archive:
                archive.writestr('document.xml', '<Document/>')
        with self.assertRaises(ValueError):
            converter.read_emmx(target)

    def test_unsafe_archive_names_rejected(self):
        for member in ['../escape', '/absolute', 'page\\bad.xml', 'a:b', './other', 'a//b']:
            with self.subTest(member=member):
                with self.assertRaises(ValueError):
                    converter.read_emmx(self.archive(extra={member: 'x'}))

    def test_unlisted_page_rejected(self):
        with self.assertRaisesRegex(ValueError, 'differ'):
            converter.read_emmx(self.archive(extra={'page/extra.xml': '<Page/>'}))

    def test_unknown_shape_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported shape'):
            converter.read_emmx(self.archive('<Page>' + topic(kind='Unknown') + '</Page>'))

    def test_text_bearing_connector_rejected(self):
        with self.assertRaises(ValueError):
            converter.read_emmx(self.archive('<Page>' + topic() + topic('2', 'label', 'MMConnector') + '</Page>'))

    def test_mixed_or_unknown_text_structure_rejected(self):
        for payload in ['prefix<pp><tp>A</tp></pp>',
                        '<pp><tp>A</tp>tail</pp>', '<pp><foreign>A</foreign></pp>']:
            xml = '<Page>'+topic().replace('<pp><tp>Root</tp></pp>', payload)+'</Page>'
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                converter.read_emmx(self.archive(xml))

    def test_duplicate_fields_rejected(self):
        xml = '<Page>' + topic().replace('<Super V=""/>', '<Super V=""/><Super V=""/>') + '</Page>'
        with self.assertRaises(ValueError):
            converter.read_emmx(self.archive(xml))

    def test_missing_or_unknown_text_fields_rejected(self):
        for payload in ['<Text/>', '<Text><TextBlock/></Text>',
                        '<Text>hidden<TextBlock><Text>Root</Text></TextBlock></Text>',
                        '<Text><TextBlock>hidden<Text>Root</Text></TextBlock></Text>',
                        '<Text><TextBlock><Text>Root</Text>hidden</TextBlock></Text>',
                        '<Text><TextBlock><Text/><Other>hidden</Other></TextBlock></Text>']:
            xml = '<Page><Shape ID="1" Type="MainIdea">'+payload+'</Shape></Page>'
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                converter.read_emmx(self.archive(xml))

    def test_missing_child_rejected(self):
        with self.assertRaises(ValueError):
            converter.read_emmx(self.archive('<Page>'+topic(children='missing')+'</Page>'))

    def test_multiple_parents_rejected(self):
        xml = '<Page>'+topic('1', children='3')+topic('2', children='3')+topic('3')+'</Page>'
        with self.assertRaises(ValueError):
            converter.read_emmx(self.archive(xml))

    def test_parent_mismatch_rejected(self):
        xml = '<Page>'+topic('1', children='2')+topic('2', parent='other')+'</Page>'
        with self.assertRaises(ValueError):
            converter.read_emmx(self.archive(xml))

    def test_cycle_and_unreachable_cycle_rejected(self):
        cycle = topic('1', parent='2', children='2')+topic('2', parent='1', children='1')
        for xml in ['<Page>'+cycle+'</Page>', '<Page>'+topic('3')+cycle+'</Page>']:
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                converter.read_emmx(self.archive(xml))

    def test_empty_or_nested_page_rejected(self):
        for xml in ['<Page/>', '<Page><Group>'+topic()+'</Group></Page>']:
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                converter.read_emmx(self.archive(xml))

    def test_malformed_page_marker_rejected(self):
        for marker in ['[]', '{"name":42}', '{"name":"x","extra":1}', '{broken']:
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                converter.read_markdown('<!-- mindmaster-page: '+marker+' -->\n# Root')
        with self.assertRaises(ValueError):
            converter.read_markdown('<!-- mindmaster-page: {"name":"empty"} -->')

    def test_xml_character_limits(self):
        for label in ['bad\x00', 'bad\ud800', 'x'*(converter.MAX_LABEL+1)]:
            with self.subTest(label=repr(label[:10])), self.assertRaises(ValueError):
                converter.validate_pages(pages([node(label)]))

    def test_depth_limit(self):
        original = pages()
        current = original[0]['roots'][0]
        for _ in range(converter.MAX_DEPTH):
            child = node()
            current['children'].append(child)
            current = child
        with self.assertRaises(ValueError):
            converter.write_markdown(original)

    def test_node_page_and_size_limits(self):
        with self.assertRaises(ValueError):
            converter.validate_pages(pages([node() for _ in range(converter.MAX_PAGE_NODES+1)]))
        with self.assertRaises(ValueError):
            converter.validate_pages([pages()[0] for _ in range(converter.MAX_PAGES+1)])
        with patch.object(converter, 'MAX_INPUT', 16):
            source = self.root / 'large.md'
            source.write_text('# '+'a'*32, encoding='utf-8')
            with self.assertRaises(ValueError):
                converter.convert(source, self.root / 'large.emmx')
        with patch.object(converter, 'MAX_ARCHIVE', 1):
            with self.assertRaises(ValueError):
                converter.read_emmx(self.archive())

    def test_xml_tree_and_member_limits(self):
        with self.assertRaises(ValueError):
            converter.xml_read(('<a>'*129+'</a>'*129).encode())
        with patch.object(converter, 'MAX_MEMBERS', 1), self.assertRaises(ValueError):
            converter.read_emmx(self.archive())

    def test_shared_node_rejected(self):
        shared = node()
        with self.assertRaises(ValueError):
            converter.validate_pages(pages([shared, shared]))

    def test_cli_success_and_failure(self):
        script = Path(__file__).with_name('mindmaster_convert.py')
        source, target = self.root / 'source.md', self.root / 'target.emmx'
        source.write_text('# Example', encoding='utf-8')
        first = subprocess.run([sys.executable, '-B', str(script), str(source), str(target)],
                               capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)['topics'], 1)
        second = subprocess.run([sys.executable, '-B', str(script), str(source), str(target)],
                                capture_output=True, text=True, encoding='utf-8')
        self.assertNotEqual(second.returncode, 0)
        self.assertIn('already exists', second.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
