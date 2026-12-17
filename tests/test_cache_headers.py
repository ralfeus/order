'''
Browsers must re-check JS/CSS with the server before using a cached copy,
so clients pick up a new version right after a deploy.
'''
from app.currencies.models.currency import Currency
from app.models.country import Country
from tests import BaseTestCase, db


class TestStaticCacheHeaders(BaseTestCase):
    def test_static_file_requires_revalidation(self):
        res = self.client.get('/static/js/utils.js')
        self.assertEqual(res.status_code, 200)
        self.assertIn('no-cache', res.headers.get('Cache-Control', ''))
        self.assertIsNotNone(res.headers.get('ETag'))
        self.assertIsNotNone(res.headers.get('Last-Modified'))
        res.close()

    def test_unchanged_static_file_returns_not_modified(self):
        res = self.client.get('/static/js/utils.js')
        etag = res.headers['ETag']
        res.close()
        res = self.client.get('/static/js/utils.js',
                              headers={'If-None-Match': etag})
        self.assertEqual(res.status_code, 304)
        res.close()

    def test_blueprint_static_file_requires_revalidation(self):
        res = self.client.get('/products/static/js/catalog.js')
        self.assertEqual(res.status_code, 200)
        self.assertIn('no-cache', res.headers.get('Cache-Control', ''))
        res.close()


class TestDynamicJsCacheHeaders(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        self.try_add_entities([
            Currency(code='KRW', name='Korean won', rate=1, base=True),
            Country(id='kr', name='Korea', currency_code='KRW')
        ])

    def test_dynamic_purchase_orders_js_requires_revalidation(self):
        res = self.client.get('/admin/purchase/dynamic/purchase_orders.js')
        self.assertEqual(res.status_code, 200)
        self.assertIn('no-cache', res.headers.get('Cache-Control', ''))
