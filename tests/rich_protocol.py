"""Fictional Google conversion protocol. Reads OOXML, not expected manifests.
This is deliberately NOT a claim that Google's converter was live-tested.
"""
import copy
import io
import json
import zipfile
from email.parser import BytesParser
from email.policy import default
from xml.etree import ElementTree as ET

import google_rich
from http_api import APIError

NS = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
      'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
      'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}


def converted_docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
        rels = {r.attrib['Id']: r.attrib['Target'] for r in ET.fromstring(archive.read('word/_rels/document.xml.rels'))}
    inline, counter = {}, [0]
    def paragraph(p):
        els = []
        for child in p:
            if child.tag.endswith('}hyperlink'):
                text = ''.join(child.itertext())
                els.append({'textRun': {'content': text, 'textStyle': {'link': {'url': rels[child.attrib['{'+NS['r']+'}id']]}}}})
            else:
                for t in child.findall('.//w:t', NS):
                    els.append({'textRun': {'content': t.text or ''}})
                for prop in child.findall('.//wp:docPr', NS):
                    counter[0] += 1; key = 'image_' + str(counter[0])
                    target = rels[child.find('.//a:blip', NS).attrib['{'+NS['r']+'}embed']]
                    inline[key] = {'inlineObjectProperties': {'embeddedObject': {'title': prop.get('title'),
                        'description': prop.get('descr'), 'imageProperties': {'contentUri': 'https://lh3.googleusercontent.com/fixture/' + target},
                        'size': {'width': {'magnitude': 400, 'unit': 'PT'}}}}}
                    els.append({'inlineObjectElement': {'inlineObjectId': key}})
        els.append({'textRun': {'content': '\n'}})
        return {'paragraph': {'elements': els}}
    def content(nodes):
        result = []
        for node in nodes:
            if node.tag.endswith('}p'): result.append(paragraph(node))
            elif node.tag.endswith('}tbl'):
                rows = []
                for row in node.findall('w:tr', NS):
                    rows.append({'tableCells': [{'content': content(cell)} for cell in row.findall('w:tc', NS)]})
                result.append({'table': {'tableRows': rows}})
        return result
    body = content(root.find('w:body', NS))
    return {'tabs': [{'documentTab': {'body': {'content': body}, 'inlineObjects': inline}}]}


class GoogleProtocol:
    def __init__(self):
        self.calls, self.files, self.doc, self.permissions = [], [], None, []
        self.uploads, self.shares = 0, 0
        self.lose_create, self.lose_share = False, False
        self.corrupt = None
        self.image_blobs = {}

    def fetch_image(self, url):
        return self.image_blobs[url]

    def __call__(self, service, url, *, payload=None, raw=None, headers=None, **kwargs):
        self.calls.append((service, url, copy.deepcopy(payload)))
        if service == 'Google OAuth': return {'access_token': 'fixture'}, {}
        if 'about?' in url: return {'importFormats': {google_rich.DOCX: [google_rich.NATIVE]}}, {}
        if '/upload/' in url:
            self.uploads += 1
            message = BytesParser(policy=default).parsebytes(('MIME-Version: 1.0\r\nContent-Type: '+headers['Content-Type']+'\r\n\r\n').encode()+raw)
            parts = list(message.iter_parts())
            meta = json.loads(parts[0].get_payload(decode=True))
            self.files = [{'id': 'fixtureDoc', **meta}]
            data = parts[1].get_payload(decode=True)
            self.doc = converted_docx(data)
            images = self.doc['tabs'][0]['documentTab']['inlineObjects']
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for index, image in enumerate(images.values(), 1):
                    uri = image['inlineObjectProperties']['embeddedObject']['imageProperties']['contentUri']
                    self.image_blobs[uri] = archive.read('word/' + uri.split('/fixture/', 1)[1])
            if self.lose_create: raise APIError('Google Drive')
            return {'id': 'fixtureDoc'}, {}
        if '/permissions' in url:
            if payload:
                # Independent readback must already have succeeded.
                assert any(service == 'Google Docs' for service, _, _ in self.calls)
                self.shares += 1
                self.permissions = [{'id': 'public', **payload}]
                if self.lose_share: raise APIError('Google Drive')
                return {'id': 'public'}, {}
            return {'permissions': self.permissions}, {}
        if service == 'Google Docs':
            data = copy.deepcopy(self.doc)
            if self.corrupt: self.corrupt(data)
            return data, {}
        if 'files?' in url: return {'files': self.files}, {}
        if '/files/' in url: return self.files[0], {}
        raise AssertionError('Unexpected Google fixture operation')
