"""Storage contracts for encrypted text and fractional ranks."""

import math

from django.core.exceptions import FieldError, ImproperlyConfigured, ValidationError
from django.db import connection, models
from django.test import TransactionTestCase, override_settings
from django.test.utils import isolate_apps

from angee.base.fields import EncryptedField, FractionalRankExhausted, FractionalRankField


@isolate_apps()
@override_settings(SECRET_KEY="field-test-key")
class RecordFieldTests(TransactionTestCase):
    def setUp(self):
        class Item(models.Model):
            secret = EncryptedField(null=True, blank=True)
            lane = models.IntegerField(default=1)
            rank = FractionalRankField()

            class Meta:
                app_label = "base"
                constraints = [models.UniqueConstraint(fields=["lane", "rank"], name="test_lane_rank")]

        self.Item = Item
        with connection.schema_editor() as editor:
            editor.create_model(Item)
        self.addCleanup(self.drop_table)

    def drop_table(self):
        with connection.schema_editor() as editor:
            editor.delete_model(self.Item)

    def test_ciphertext_and_round_trip(self):
        items = self.Item.objects
        for value in ("sëcret", "sëcret", "", None):
            items.create(secret=value)
        with connection.cursor() as cursor:
            cursor.execute("SELECT secret FROM base_item ORDER BY id")
            tokens = [row[0] for row in cursor.fetchall()]
        self.assertNotEqual(tokens[0], tokens[1])
        self.assertNotIn("sëcret", tokens)
        self.assertIsNone(tokens[-1])
        self.assertEqual(list(items.order_by("id").values_list("secret", flat=True)), ["sëcret", "sëcret", "", None])
        self.assertEqual(items.filter(secret__isnull=True).count(), 1)
        with self.settings(SECRET_KEY="changed"):
            item = items.first()
            with self.assertRaises(ImproperlyConfigured):
                _ = item.secret

    def test_reject_invalid_secret_operations(self):
        with self.assertRaises(ImproperlyConfigured):
            EncryptedField(unique=True)
        with self.assertRaises(FieldError):
            self.Item.objects.filter(secret="x").exists()
        with self.assertRaises(FieldError):
            self.Item.objects.update(secret=models.Value("x"))

    def test_contextual_append(self):
        items = self.Item.objects
        first = self.Item()
        first.full_clean()
        first.save()
        self.assertEqual(first.rank, 1024)
        self.assertEqual(items.create(rank=1500).rank, 1500)
        self.assertEqual(items.create().rank, 2524)
        self.assertEqual(items.create(lane=2).rank, 1024)

    def test_rank_bounds(self):
        between = FractionalRankField.get_rank_between
        self.assertEqual(between(None, 1024), 0)
        self.assertEqual(between(1, 2), 1.5)
        self.assertEqual(between(1, None), 1025)
        with self.assertRaises(ValueError):
            between(2, 1)
        with self.assertRaises(FractionalRankExhausted):
            between(1, math.nextafter(1, 2))
        for value in (math.nan, math.inf, -math.inf):
            with self.assertRaises(ValidationError):
                self.Item.objects.create(rank=value)
