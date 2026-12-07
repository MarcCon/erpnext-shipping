# Copyright (c) 2020, Frappe and Contributors
# See license.txt

import io
import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from pypdf import PdfWriter

from erpnext_shipping.erpnext_shipping.doctype.sendcloud.sendcloud import (
	LABELS_URL,
	PARCELS_URL,
	SendCloudUtils,
)
from erpnext_shipping.erpnext_shipping.shipping import (
	create_shipment,
	fetch_shipping_rates,
	print_shipping_label,
)

REQUESTS_POST = "erpnext_shipping.erpnext_shipping.doctype.sendcloud.sendcloud.requests.post"
REQUESTS_GET = "erpnext_shipping.erpnext_shipping.doctype.sendcloud.sendcloud.requests.get"


def shipping_option(code, carrier, name, quotes, quote_error=None, export_documents=False):
	return {
		"code": code,
		"name": name,
		"carrier": {"code": carrier.lower(), "name": carrier},
		"quotes": quotes,
		"quote_error": quote_error,
		"requirements": {
			"fields": [],
			"export_documents": export_documents,
			"is_service_point_required": False,
		},
	}


PRICED_OPTION = shipping_option(
	"dhl:paket",
	"DHL",
	"DHL Paket",
	quotes=[{"price": {"total": {"value": "5.90", "currency": "EUR"}}}],
)
UNPRICED_OPTION = shipping_option(
	"ups:standard",
	"UPS",
	"UPS Standard",
	quotes=[],
	quote_error={
		"code": "no_price_for_route",
		"title": "Price missing",
		"description": "No price is available for this route.",
	},
)


class TestSendCloud(FrappeTestCase):
	def setUp(self):
		frappe.db.set_single_value("LetMeShip", "enabled", 0)
		settings = frappe.get_single("SendCloud")
		settings.enabled = 1
		settings.api_key = "test-key"
		settings.api_secret = "test-secret"
		settings.use_party_name_as_company_name = 0
		settings.use_multicollo = 0
		settings.save()

	def make_address(self, title):
		# ERPNext renders the address on save, which needs an Address Template
		if not frappe.db.exists("Address Template", "Germany"):
			frappe.get_doc({"doctype": "Address Template", "country": "Germany"}).insert()

		return frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": title,
				"address_type": "Shipping",
				"address_line1": "Teststrasse 1",
				"city": "Berlin",
				"pincode": "10115",
				"country": "Germany",
			}
		).insert()

	def test_unpriced_options_are_returned_with_reason(self):
		pickup_address = self.make_address("Test Pickup")
		delivery_address = self.make_address("Test Delivery")
		response = MagicMock()
		response.json.return_value = {"data": [UNPRICED_OPTION, PRICED_OPTION]}

		with patch(REQUESTS_POST, return_value=response):
			services = fetch_shipping_rates(
				pickup_from_type="Company",
				delivery_to_type="Customer",
				pickup_address_name=pickup_address.name,
				delivery_address_name=delivery_address.name,
				parcels=json.dumps([{"weight": 1, "count": 1}]),
				description_of_content="Test",
				pickup_date="2026-01-01",
				value_of_goods=10,
			)

		service_names = [service.service_name for service in services]
		self.assertEqual(service_names, ["DHL Paket", "UPS Standard"])

		unpriced_service = services[1]
		self.assertIsNone(unpriced_service.get("total_price"))
		self.assertEqual(unpriced_service.quote_error_title, "Price missing")
		self.assertEqual(unpriced_service.quote_error_description, "No price is available for this route.")

	def test_multicollo_rates_are_fetched_for_all_parcels(self):
		frappe.db.set_single_value("SendCloud", "use_multicollo", 1)
		# SendCloud returns one quote per parcel, and only the options that can book all parcels together
		response = MagicMock()
		response.json.return_value = {
			"data": [
				shipping_option(
					"dpd:classic",
					"DPD",
					"DPD Business",
					quotes=[
						{"price": {"total": {"value": "7.73", "currency": "EUR"}}},
						{"price": {"total": {"value": "10.93", "currency": "EUR"}}},
					],
				)
			]
		}

		with patch(REQUESTS_POST, return_value=response) as post:
			services = self.fetch_rates(
				[
					{"weight": 2, "count": 1},
					{"weight": 15, "length": 30, "width": 20, "height": 10, "count": 1},
				]
			)

		post.assert_called_once()
		parcels = post.call_args.kwargs["json"]["parcels"]
		self.assertEqual([parcel["weight"]["value"] for parcel in parcels], [2, 15])
		self.assertNotIn("dimensions", parcels[0])
		self.assertEqual(parcels[1]["dimensions"]["length"], 30)

		self.assertEqual(len(services), 1)
		self.assertTrue(services[0].multicollo)
		self.assertEqual(services[0].total_price, 18.66)

	def test_no_multicollo_rates_without_setting(self):
		response = MagicMock()
		response.json.return_value = {"data": [PRICED_OPTION]}

		with patch(REQUESTS_POST, return_value=response) as post:
			services = self.fetch_rates([{"weight": 2, "count": 2}])

		self.assertEqual(len(post.call_args.kwargs["json"]["parcels"]), 1)
		self.assertFalse(services[0].multicollo)
		self.assertEqual(services[0].total_price, 11.8)

	def fetch_rates(self, parcels):
		pickup_address = self.make_address("Test Pickup")
		delivery_address = self.make_address("Test Delivery")
		return fetch_shipping_rates(
			pickup_from_type="Company",
			delivery_to_type="Customer",
			pickup_address_name=pickup_address.name,
			delivery_address_name=delivery_address.name,
			parcels=json.dumps(parcels),
			description_of_content="Test",
			pickup_date="2026-01-01",
			value_of_goods=10,
		)

	def test_rates_tell_if_customs_documents_are_needed(self):
		service = SendCloudUtils().get_service_dict(
			shipping_option("dhl_de:weltpaket", "DHL", "DHL Weltpaket", quotes=[], export_documents=True),
			parcels=[{"weight": 1, "count": 1}],
		)
		self.assertTrue(service.export_documents)

	def test_unpriced_service_cannot_be_booked(self):
		service_data = json.dumps(
			{
				"service_provider": "SendCloud",
				"carrier": "UPS",
				"service_name": "UPS Standard",
				"service_id": "ups:standard",
			}
		)

		with patch(REQUESTS_POST) as post, self.assertRaises(frappe.ValidationError):
			create_shipment(
				shipment="does-not-matter",
				pickup_from_type="Company",
				delivery_to_type="Customer",
				pickup_address_name="does-not-matter",
				delivery_address_name="does-not-matter",
				shipment_parcel="[]",
				description_of_content="Test",
				pickup_date="2026-01-01",
				value_of_goods=10,
				service_data=service_data,
			)

		post.assert_not_called()

	def test_label_uses_address_title_by_default(self):
		payload = self.announce_payload(delivery_company_name="Kunde GmbH")
		self.assertEqual(payload["to_address"]["company_name"], "Kunde GmbH-Shipping")

	def test_label_uses_party_name_when_enabled(self):
		frappe.db.set_single_value("SendCloud", "use_party_name_as_company_name", 1)
		payload = self.announce_payload(delivery_company_name="Kunde GmbH")
		self.assertEqual(payload["to_address"]["company_name"], "Kunde GmbH")

	def test_label_falls_back_to_address_title_without_party(self):
		frappe.db.set_single_value("SendCloud", "use_party_name_as_company_name", 1)
		payload = self.announce_payload(delivery_company_name=None)
		self.assertEqual(payload["to_address"]["company_name"], "Kunde GmbH-Shipping")

	def test_multicollo_announces_all_parcels_as_one_shipment(self):
		response = MagicMock()
		response.json.return_value = {
			"data": {"parcels": [{"id": 1, "tracking_number": "1Z1"}, {"id": 2, "tracking_number": "1Z2"}]}
		}

		post, shipment_info = self.announce(multicollo=True, parcel_count=2, response=response)

		post.assert_called_once()
		parcels = post.call_args.kwargs["json"]["parcels"]
		self.assertEqual(
			[parcel["order_number"] for parcel in parcels], ["_T-SHIPMENT-CUSTOMS-1", "_T-SHIPMENT-CUSTOMS-2"]
		)
		self.assertEqual(shipment_info["shipment_id"], "1, 2")
		self.assertEqual(shipment_info["awb_number"], "1Z1, 1Z2")

	def test_parcels_are_announced_separately_without_multicollo(self):
		post, shipment_info = self.announce(multicollo=False, parcel_count=2)

		self.assertEqual(post.call_count, 2)
		for call in post.call_args_list:
			self.assertEqual(len(call.kwargs["json"]["parcels"]), 1)
		self.assertEqual(shipment_info["shipment_id"], "1, 1")

	def test_no_customs_data_without_export_documents(self):
		delivery_note = self.make_delivery_note()
		payload = self.announce_payload(delivery_notes=[delivery_note], export_documents=False)

		self.assertNotIn("customs_information", payload)
		self.assertNotIn("parcel_items", payload["parcels"][0])

	def test_customs_data_is_sent_with_export_documents(self):
		delivery_note = self.make_delivery_note()
		payload = self.announce_payload(delivery_notes=[delivery_note], export_documents=True)

		self.assertEqual(
			payload["parcels"][0]["parcel_items"],
			[
				{
					"item_id": f"{delivery_note}-1",
					"sku": "_Test Customs Item",
					"description": "Kaffeemühle",
					"quantity": 2,
					"weight": {"value": 0.25, "unit": "kg"},
					"price": {"value": "25.0", "currency": "EUR"},
					"hs_code": "85094000",
					"origin_country": "DE",
				}
			],
		)
		self.assertEqual(
			payload["customs_information"],
			{
				"invoice_number": delivery_note,
				"invoice_date": "2026-01-01",
				"export_reason": "commercial_goods",
				"export_type": "commercial_b2b",
				"tax_numbers": {
					"sender": [
						{"name": "EORI", "country_code": "DE", "value": "DE1234567"},
						{"name": "VAT", "country_code": "DE", "value": "DE123456789"},
					],
					"receiver": [{"name": "VAT", "country_code": "CH", "value": "CHE-123.456.789"}],
					"importer_of_record": [],
				},
			},
		)

	def test_missing_customs_data_blocks_booking(self):
		delivery_note = self.make_delivery_note(customs_tariff_number=None)

		with self.assertRaises(frappe.ValidationError) as error:
			self.announce_payload(delivery_notes=[delivery_note], export_documents=True)

		self.assertIn("Customs Tariff Number", str(error.exception))

	def test_customs_data_needs_sender_tax_id(self):
		# SendCloud requires the sender's VAT number for commercial exports
		delivery_note = self.make_delivery_note()
		company = frappe.db.get_value("Delivery Note", delivery_note, "company")
		frappe.db.set_value("Company", company, "tax_id", None)
		self.addCleanup(frappe.db.set_value, "Company", company, "tax_id", "DE123456789")

		with self.assertRaises(frappe.ValidationError) as error:
			self.announce_payload(delivery_notes=[delivery_note], export_documents=True)

		self.assertIn("Tax ID", str(error.exception))

	def test_returns_with_customs_are_not_supported(self):
		delivery_note = self.make_delivery_note()
		frappe.db.set_value("Delivery Note", delivery_note, "is_return", 1)

		with self.assertRaises(frappe.ValidationError) as error:
			self.announce_payload(delivery_notes=[delivery_note], export_documents=True)

		self.assertIn("Return", str(error.exception))

	def test_customs_data_refers_to_the_first_delivery_note(self):
		delivery_notes = sorted([self.make_delivery_note(), self.make_delivery_note()])
		payload = self.announce_payload(delivery_notes=delivery_notes, export_documents=True)

		self.assertEqual(payload["customs_information"]["invoice_number"], delivery_notes[0])
		self.assertEqual(len(payload["parcels"][0]["parcel_items"]), 2)

	def test_customs_documents_are_attached_with_the_label(self):
		frappe.db.delete("Shipment", {"name": "_T-SHIPMENT-LABEL"})
		frappe.get_doc(
			{
				"doctype": "Shipment",
				"name": "_T-SHIPMENT-LABEL",
				"service_provider": "SendCloud",
				"shipment_id": "123",
				"docstatus": 1,
			}
		).db_insert()
		pdf = io.BytesIO()
		writer = PdfWriter()
		writer.add_blank_page(width=100, height=100)
		writer.write(pdf)
		responses = {
			f"{LABELS_URL}/123": {"label": {"label_printer": "https://sendcloud.test/label"}},
			f"{PARCELS_URL}/123": {
				"parcel": {
					"documents": [
						{"type": "label", "link": "https://sendcloud.test/label"},
						{"type": "cn23", "link": "https://sendcloud.test/cn23"},
					]
				}
			},
			"https://sendcloud.test/label": pdf.getvalue(),
			"https://sendcloud.test/cn23": pdf.getvalue(),
		}

		def get(url, **kwargs):
			response = MagicMock()
			response.json.return_value = responses[url]
			response.content = responses[url]
			return response

		with patch(REQUESTS_GET, side_effect=get):
			file_urls = print_shipping_label("_T-SHIPMENT-LABEL")

		self.assertEqual(len(file_urls), 2)
		self.assertEqual(
			sorted(
				frappe.get_all(
					"File",
					filters={"attached_to_doctype": "Shipment", "attached_to_name": "_T-SHIPMENT-LABEL"},
					pluck="file_name",
				)
			),
			["cn23__T-SHIPMENT-LABEL_1.pdf", "label__T-SHIPMENT-LABEL_1.pdf"],
		)

	def test_customs_shipment_with_several_parcels_needs_multicollo(self):
		delivery_note = self.make_delivery_note()

		with self.assertRaises(frappe.ValidationError):
			self.announce_payload(delivery_notes=[delivery_note], export_documents=True, parcel_count=2)

	def test_customs_shipment_with_several_parcels_and_multicollo(self):
		delivery_note = self.make_delivery_note()
		response = MagicMock()
		response.json.return_value = {"data": {"parcels": [{"id": 1}, {"id": 2}]}}
		post, shipment_info = self.announce(
			delivery_notes=[delivery_note],
			export_documents=True,
			multicollo=True,
			parcel_count=2,
			response=response,
		)

		post.assert_called_once()
		self.assertEqual(shipment_info["shipment_id"], "1, 2")
		payload = post.call_args.kwargs["json"]
		self.assertEqual(len(payload["parcels"]), 2)
		self.assertEqual(payload["customs_information"]["invoice_number"], delivery_note)
		# We don't know which goods are in which parcel, so all items go with the first parcel
		self.assertEqual(len(payload["parcels"][0]["parcel_items"]), 1)
		self.assertNotIn("parcel_items", payload["parcels"][1])

	def make_delivery_note(self, customs_tariff_number="85094000"):
		"""Insert a Shipment and a submitted Delivery Note with one Item, skipping ERPNext's validations.

		The test site might not have the master data (accounts, warehouses, ...) a real Delivery Note needs.
		"""
		company = "_Test Customs Company"
		if not frappe.db.exists("Company", company):
			frappe.get_doc(
				{
					"doctype": "Company",
					"name": company,
					"company_name": company,
					"abbr": "_TCC",
					"country": "Germany",
					"default_currency": "EUR",
					"tax_id": "DE123456789",
					"eori_number": "DE1234567",
				}
			).db_insert()

		if customs_tariff_number and not frappe.db.exists("Customs Tariff Number", customs_tariff_number):
			frappe.get_doc(
				{"doctype": "Customs Tariff Number", "tariff_number": customs_tariff_number}
			).insert()

		frappe.db.delete("Item", {"name": "_Test Customs Item"})
		frappe.get_doc(
			{
				"doctype": "Item",
				"name": "_Test Customs Item",
				"item_code": "_Test Customs Item",
				"item_name": "Kaffeemühle",
				"stock_uom": "Nos",
				"customs_tariff_number": customs_tariff_number,
				"country_of_origin": "Germany",
			}
		).db_insert()

		frappe.db.delete("Shipment", {"name": "_T-SHIPMENT-CUSTOMS"})
		frappe.get_doc(
			{
				"doctype": "Shipment",
				"name": "_T-SHIPMENT-CUSTOMS",
				"shipment_type": "Goods",
				"pickup_date": "2026-01-02",
			}
		).db_insert()

		name = frappe.generate_hash(length=10)
		delivery_note = frappe.get_doc(
			{
				"doctype": "Delivery Note",
				"name": name,
				"company": company,
				"customer": "_Test Customs Customer",
				"currency": "EUR",
				"posting_date": "2026-01-01",
				"tax_id": "CHE-123.456.789",
				"docstatus": 1,
				"items": [
					{
						"name": f"{name}-1",
						"item_code": "_Test Customs Item",
						"item_name": "Kaffeemühle",
						"stock_qty": 2,
						"net_amount": 50,
						"weight_per_unit": 0.25,
						"weight_uom": "Kg",
					}
				],
			}
		)
		delivery_note.db_insert()
		for item in delivery_note.items:
			item.db_insert()

		return name

	def announce_payload(self, **kwargs):
		"""Announce a shipment with a mocked SendCloud API and return the payload sent."""
		post, _shipment_info = self.announce(**kwargs)
		return post.call_args.kwargs["json"]

	def announce(
		self,
		delivery_company_name="Kunde GmbH",
		delivery_notes=None,
		export_documents=False,
		multicollo=False,
		parcel_count=1,
		response=None,
	):
		"""Announce a shipment with a mocked SendCloud API and return the mocked post and the result."""
		delivery_address = frappe._dict(
			address_title="Kunde GmbH-Shipping",
			address_line1="Lieferweg 2",
			pincode="8001",
			city="Zürich",
			country_code="ch",
		)
		pickup_address = frappe._dict(
			address_title="Test Pickup",
			address_line1="Teststrasse 1",
			pincode="10115",
			city="Berlin",
			country_code="de",
		)
		contact = frappe._dict(first_name="Erika", last_name="Muster", phone="+49 30 1234", email_id="")
		service_info = {
			"carrier": "UPS",
			"service_name": "UPS Standard",
			"service_id": "ups:standard",
			"total_price": 9.5,
			"multicollo": multicollo,
			"export_documents": export_documents,
		}
		if response is None:
			response = MagicMock()
			response.json.return_value = {"data": {"parcels": [{"id": 1, "tracking_number": "1Z"}]}}

		with patch(REQUESTS_POST, return_value=response) as post:
			shipment_info = SendCloudUtils().create_shipment(
				shipment="_T-SHIPMENT-CUSTOMS",
				pickup_address=pickup_address,
				pickup_contact=contact,
				delivery_address=delivery_address,
				delivery_company_name=delivery_company_name,
				delivery_contact=contact,
				service_info=service_info,
				shipment_parcel=json.dumps([{"weight": 1, "count": parcel_count}]),
				delivery_notes=delivery_notes,
			)

		return post, shipment_info
