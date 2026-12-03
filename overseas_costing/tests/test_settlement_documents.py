from io import BytesIO
import hashlib
import json
from types import SimpleNamespace

import pytest

from overseas_costing.tests.test_logistics_settlement import store, source


def workbook(title, rows):
    from openpyxl import Workbook
    book=Workbook(); sheet=book.active; sheet.title=title
    for row in rows: sheet.append(row)
    output=BytesIO(); book.save(output)
    return output.getvalue()


def test_full_original_sheet_has_complete_rows_but_partial_sheet_does_not():
    from overseas_costing.services.logistics_settlement.documents import parse_document
    rows=[['物料编码','数量','单位'],['A',2,'件'],['A',3,'箱']]
    assert parse_document(workbook('完整货物明细',rows),'cargo.xlsx')['tables'][0]['complete']
    assert not parse_document(workbook('货物片段',rows),'cargo.xlsx')['tables'][0]['complete']


def test_generic_packing_template_is_recognized_as_packing_table():
    """通用装箱单模板（核算系统）.xlsx 的数量/金额列是「总个数」「总价(人民币)」，
    旧锚点集合只认 数量/cantidad/金额/importe，导致该模板 tables=[] 被判
    「未识别出可核对的明细表」而打入仅审计 + Other。必须能识别为 packing 表。"""

    from overseas_costing.services.logistics_settlement.documents import parse_document
    rows=[
        ['对应钉钉采购订单号','品目编码Item code','中文品名','单价(人民币)','总个数','总净重(kg)','总价(人民币)'],
        ['202609221705000543719','FL004116','笔式万用表',25,50,12.35,1250],
        ['202607090338000050291','FL000817','文件夹',0.62,210,6.5,130.2],
    ]
    result=parse_document(workbook('装箱单主表',rows),'通用装箱单模板（核算系统）.xlsx')

    assert result['tables'], result['issues']
    assert result['issues']==[]
    first=result['tables'][0]
    assert first['kind']=='packing'
    assert len(first['rows'])==2
    labels={cell['name'] for cell in first['rows'][0]['rowValue']}
    assert '总个数' in labels and '总价(人民币)' in labels


def test_cached_attachment_is_not_redownloaded_or_reparsed(store):
    from overseas_costing.services.logistics_settlement.documents import enrich_raw
    data=workbook('完整货物明细',[['物料编码','数量','单位'],['A',2,'件']])
    row=source('E'); row['attachments']=[{'file_id':'f','file_name':'cargo.xlsx','bucket':'other-bucket','object_key':'immutable-key','archive_status':'archived','sha256':hashlib.sha256(data).hexdigest(),'actual_size':len(data),'archive_quality':'original'}]
    seen=[]
    def reader(manifest):
        seen.append((manifest['bucket'],manifest['object_key']));return data
    first=enrich_raw(store,row,reader=reader)
    second=enrich_raw(store,row,reader=reader)
    assert len(seen)==1 and first==second
    from overseas_costing.services.logistics_settlement.model import parse_source
    assert parse_source(first,logistics_codes={'logistics'})['goods_complete']


def test_preview_archive_cannot_claim_complete_goods(store):
    from overseas_costing.services.logistics_settlement.documents import enrich_raw
    from overseas_costing.services.logistics_settlement.model import parse_source
    data=workbook('完整货物明细',[['物料编码','数量','单位'],['A',2,'件']])
    row=source('E');row['attachments']=[{'file_id':'f','file_name':'cargo.xlsx','archive_status':'archived','archive_quality':'preview','sha256':'h'}]
    result=parse_source(enrich_raw(store,row,reader=lambda m:data),logistics_codes={'logistics'})
    assert not result['goods_complete'] and result['documents'][0]['tables']


def test_service_billing_quantity_does_not_turn_fee_table_into_goods(store):
    from overseas_costing.services.logistics_settlement.documents import enrich_raw
    from overseas_costing.services.logistics_settlement.model import parse_source
    from overseas_costing.services.logistics_settlement.application import plan_application
    data=workbook('完整费用明细',[['费用名称','数量','单位','金额'],['清关费',1,'票',100]])
    raw=source('E',amount='100');raw['attachments']=[{'file_id':'f','file_name':'bill.xlsx','archive_status':'archived','content_quality':'original','sha256':'h'}]
    parsed=parse_source(enrich_raw(store,raw,reader=lambda _:data),logistics_codes={'logistics'})
    assert parsed['documents'][0]['tables'][0]['kind']=='fee'
    assert not parsed['goods'] and parsed['coverage']=='unknown'
    assert not plan_application(parsed,[],[{'name':'c','rule_code':'customs_fee','amount':20}],binding_id='b')['ready']


def test_private_file_size_limit_keeps_parsed_source_and_records_cache_gap(store):
    from overseas_costing.services.logistics_settlement.documents import enrich_raw
    data=workbook('完整货物明细',[['物料编码','数量','单位'],['A',2,'件']])
    row=source('E');row['attachments']=[{'file_id':'f','file_name':'cargo.xlsx','archive_status':'archived','archive_quality':'original','sha256':'large'}]
    class MaxFileSizeReachedError(Exception):
        pass
    def cache_file(*_):
        raise MaxFileSizeReachedError('File size exceeded the maximum allowed size of 10.0 MB')
    result=enrich_raw(store,row,reader=lambda _:data,cache_file=cache_file)
    doc=result['settlement_documents'][0]
    assert doc['tables'] and not doc.get('file_url') and doc['cache_issues']
    assert store.count('document')==1


@pytest.mark.parametrize(('file_name', 'missing_tool'), [
    ('运费扫描件.png', 'tesseract'),
    ('运费扫描件.pdf', 'pdftoppm'),
])
def test_logistics_draft_and_private_scan_survive_missing_ocr_and_recover_on_reconcile(
    store, monkeypatch, tmp_path, file_name, missing_tool,
):
    from overseas_costing.services import attachment_parse_service
    from overseas_costing.services.logistics_settlement import runtime
    from overseas_costing.services.logistics_settlement.documents import enrich_raw
    from overseas_costing.services.logistics_settlement.jobs import run_step, start_job
    from overseas_costing.tests.test_settlement_runtime import attach_runtime
    from overseas_costing.tests.test_settlement_writer import Ledger

    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setattr(attachment_parse_service, 'extract_pdf_text_with_method', lambda **_: ('', 'pypdf'))
    ledger = Ledger(store)
    attach_runtime(monkeypatch, store, ledger)
    monkeypatch.setattr(runtime, 'frappe', SimpleNamespace(conf={}))
    content = b'original scanned attachment'
    manifest = {'file_id': 'scan', 'file_name': file_name, 'archive_status': 'archived',
                'bucket': 'private', 'object_key': 'source-object', 'content_quality': 'original',
                'sha256': hashlib.sha256(content).hexdigest(), 'actual_size': len(content)}
    row = {**source('L', 'logistics'), 'business_id': 'APP-1', 'archive_revision': 'v1', 'attachments': [manifest]}
    reads, private_files, fetches = [], [], []

    class Archive:
        def page(self, **_):
            return {'items': [row], 'next_cursor': None, 'has_more': False}

        def inventory_page(self, **_):
            ref = {key: row[key] for key in ('corp_id', 'process_instance_id', 'archive_revision')}
            return {'items': [ref], 'next_cursor': None, 'has_more': False}

        def get_sources(self, pairs):
            fetches.append(pairs)
            return [row]

    def read(attachment):
        assert attachment == manifest
        reads.append(attachment['file_id'])
        return content

    def cache_file(data, name):
        private_files.append((data, name))
        return '/private/files/scan'

    def run(mode):
        job = start_job(store, mode=mode, actor='test')
        for _ in range(8):
            job = run_step(store, Archive(), job['id'], logistics_codes={'logistics'},
                           prepare_source=lambda raw: enrich_raw(store, raw, reader=read, cache_file=cache_file,
                                                                  defer_missing_ocr=True),
                           apply_source=runtime.apply_source)
            if job['status'] in {'completed', 'partial', 'failed'}:
                break
        assert job['status'] == 'completed'
        return job

    assert run('incremental')['processed_count'] == 1
    saved = store.find('source')[0]
    doc = saved['documents'][0]
    assert doc['status'] == 'pending' and missing_tool in ' '.join(doc['issues'])
    assert doc['manifest'] == manifest and doc['file_url'] == '/private/files/scan'
    assert not doc['tables'] and not saved['fees']
    draft = ledger.rows('batch')[0]
    assert draft['status'] == 'Draft' and len(ledger.rows('version')) == 1
    attachment = ledger.rows('attachment')[0]
    assert attachment['file_url'] == doc['file_url'] and attachment['parse_status'] == 'Queued'
    assert run('reconcile')['unchanged_count'] == 1
    assert not fetches and len(reads) == 1

    for name, body in [('pdftoppm', 'printf image > "$5-1.png"'),
                       ('tesseract', 'printf "FREIGHT QUOTE 12345 USD"')]:
        executable = tmp_path / name
        executable.write_text('#!/bin/sh\n' + body + '\n')
        executable.chmod(0o755)
    assert run('reconcile')['processed_count'] == 1
    refreshed = store.get('source', saved['id'])
    doc = refreshed['documents'][0]
    assert doc['id'] == saved['documents'][0]['id'] and doc['file_url'] == '/private/files/scan'
    assert doc['status'] == 'review' and doc['preview']['text_excerpt']
    assert missing_tool not in ' '.join(doc['issues']) and not refreshed['fees'] and not ledger.rows('rule')
    assert store.count('document') == store.count('batch_map') == store.count('attachment_map') == 1
    assert store.find('attachment_map')[0]['document'] == doc
    assert len(ledger.rows('batch')) == len(ledger.rows('version')) == len(ledger.rows('attachment')) == 1
    updated = ledger.get('attachment', attachment['name'])
    assert updated['parse_status'] == 'Draft'
    assert json.loads(updated['parse_result_json'])['settlement_document']['status'] == 'review'
    assert run('reconcile')['unchanged_count'] == 1
    assert len(reads) == 2 and fetches == [[('C', 'L')]] and private_files == [(content, file_name)]


@pytest.mark.parametrize('failure', ['download', 'persist', 'recognition'])
def test_other_scan_failures_still_fail_the_load(store, monkeypatch, tmp_path, failure):
    from overseas_costing.services.logistics_settlement.documents import enrich_raw

    monkeypatch.setenv('PATH', str(tmp_path))
    if failure == 'recognition':
        tool = tmp_path / 'tesseract'
        tool.write_text('#!/bin/sh\nexit 2\n')
        tool.chmod(0o755)
    row = {**source('L', 'logistics'), 'attachments': [
        {'file_id': 'scan', 'file_name': 'scan.png', 'archive_status': 'archived', 'sha256': 'scan-hash'}]}

    def read(_):
        if failure == 'download':
            raise RuntimeError('archive integrity check failed')
        return b'scan'

    def cache_file(*_):
        raise PermissionError('private file denied')

    expected = {'download': 'archive integrity', 'persist': 'private file denied', 'recognition': 'OCR 处理失败'}
    with pytest.raises((RuntimeError, PermissionError), match=expected[failure]):
        enrich_raw(store, row, reader=read, cache_file=cache_file, defer_missing_ocr=True)
    assert store.count('document') == 0


@pytest.mark.parametrize(('process_code', 'include_unclassified', 'expected'), [
    ('official-logistics', False, 'pending'),
    ('expense', False, 'failed'),
    ('lookalike', True, 'failed'),
])
def test_prepare_source_defers_missing_ocr_only_for_configured_logistics(
    store, monkeypatch, tmp_path, process_code, include_unclassified, expected,
):
    from overseas_costing.integrations.dingtalk_approval_source import MinioArchiveClient
    from overseas_costing.services import import_service
    from overseas_costing.services.logistics_settlement import runtime

    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setattr(runtime, 'logistics_codes', lambda: {'official-logistics'})
    monkeypatch.setattr(runtime.Store, 'frappe', lambda: store)
    monkeypatch.setattr(import_service, '_get_minio_archive_client', lambda: SimpleNamespace(client=object()))
    monkeypatch.setattr(MinioArchiveClient, 'download', lambda self, manifest: (b'original', {}))
    file = SimpleNamespace(insert=lambda **_: SimpleNamespace(file_url='/private/files/scan'))
    monkeypatch.setattr(runtime, 'frappe', SimpleNamespace(get_doc=lambda _: file))
    raw = source('L', process_code, text='国际物流')
    raw['attachments'] = [{'file_id': 'scan', 'file_name': '国际物流.png', 'archive_status': 'archived',
                           'bucket': 'private', 'object_key': 'original', 'sha256': 'hash'}]
    if expected == 'pending':
        result = runtime.prepare_source(raw, include_unclassified=include_unclassified)
        assert result['settlement_documents'][0]['status'] == expected
    else:
        with pytest.raises(RuntimeError, match='tesseract'):
            runtime.prepare_source(raw, include_unclassified=include_unclassified)
        assert not store.count('document')
