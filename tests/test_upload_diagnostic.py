"""The upload diagnostic logs fixed-shape facts only, never names or URLs."""
import json
import unittest
from types import SimpleNamespace

from scripts.automatic_onedrive_archive import masked_text, write_diagnostic


class UploadDiagnosticTests(unittest.TestCase):
    def test_person_and_file_names_are_masked(self):
        out = masked_text('Christian Faye Lund requested files')
        self.assertNotIn('Christian', out)
        self.assertNotIn('Lund', out)
        self.assertIn('requested files', out)
        self.assertEqual(masked_text('You uploaded 2 files'), 'You uploaded N files')

    def test_write_diagnostic_has_no_url_query_or_names(self):
        name = 'secret_name.trbk'
        body = json.dumps({'id': 'abc', 'name': name, 'size': 5, 'file': {}, 'extra': 'x'}).encode()
        response = SimpleNamespace(status=201, headers={'content-type': 'application/json'}, body=lambda: body)
        request = SimpleNamespace(method='POST', resource_type='xhr', response=lambda: response,
                                  url='https://t.sharepoint.com/sites/x/_api/web/Files/add(url=%27secret%27)?token=SECRET')
        out = write_diagnostic(request, 't.sharepoint.com', name, 5)
        text = json.dumps(out)
        for forbidden in ('SECRET', 'secret', 'token', 'sites', 'extra'):
            self.assertNotIn(forbidden, text)
        self.assertEqual(out['status'], 201)
        self.assertTrue(out['name_match'] and out['size_match'])
        self.assertEqual(out['host'], 'same')


if __name__ == '__main__':
    unittest.main()
