# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
import re

import frappe
import requests
from erpnext.stock.doctype.item.item import get_uom_conv_factor
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt
from frappe.utils.data import get_link_to_form
from requests.exceptions import HTTPError

from erpnext_shipping.erpnext_shipping.utils import show_error_alert

SENDCLOUD_PROVIDER = "SendCloud"
WEIGHT_DECIMALS = 3
CURRENCY_DECIMALS = 2

BASE_URL = "https://panel.sendcloud.sc/api"
SHIPPING_OPTIONS_URL = f"{BASE_URL}/v3/shipping-options"
SHIPMENTS_URL = f"{BASE_URL}/v3/shipments"
SHIPMENTS_ANNOUNCE_URL = f"{SHIPMENTS_URL}/announce"
LABELS_URL = f"{BASE_URL}/v2/labels"
PARCELS_URL = f"{BASE_URL}/v2/parcels"


class SendCloud(Document):
	pass


class SendCloudUtils:
	def __init__(self):
		settings = frappe.get_single("SendCloud")
		self.api_key = settings.api_key
		self.api_secret = settings.get_password("api_secret")
		self.enabled = settings.enabled
		self.use_party_name_as_company_name = settings.get("use_party_name_as_company_name")
		self.use_multicollo = settings.use_multicollo

		if not self.enabled:
			link = get_link_to_form("SendCloud", "SendCloud", _("SendCloud Settings"))
			frappe.throw(_("Please enable SendCloud Integration in {0}").format(link))

	def get_available_services(self, delivery_address, pickup_address, parcels: list[dict]):
		# Retrieve rates at SendCloud from specification stated.
		if not self.enabled or not self.api_key or not self.api_secret:
			return []

		max_weight = max(parcel.get("weight", 0) for parcel in parcels)
		max_length = max(parcel.get("length", 0) for parcel in parcels)
		max_width = max(parcel.get("width", 0) for parcel in parcels)
		max_height = max(parcel.get("height", 0) for parcel in parcels)

		for parcel in parcels:
			self.warn_partial_dimensions(parcel)

		to_country = delivery_address.country_code.upper()
		from_country = pickup_address.country_code.upper()

		# With multicollo, SendCloud only returns the shipping options that can book all parcels as one
		# shipment, even if other options say `multicollo: true` (e.g. UPS without a direct contract).
		parcel_count = sum(parcel.get("count", 1) for parcel in parcels)
		multicollo = self.use_multicollo and parcel_count > 1
		if multicollo:
			rate_parcels = [
				self.get_rate_parcel(parcel) for parcel in parcels for _i in range(parcel.get("count", 1))
			]
		else:
			rate_parcels = [
				self.get_rate_parcel(
					{"weight": max_weight, "length": max_length, "width": max_width, "height": max_height}
				)
			]

		payload = {
			"from_address": {
				"country_code": from_country,
				"postal_code": pickup_address.pincode,
				"city": pickup_address.city,
				"address_line_1": pickup_address.address_line1,
			},
			"to_address": {
				"country_code": to_country,
				"postal_code": delivery_address.pincode,
				"city": delivery_address.city,
				"address_line_1": delivery_address.address_line1,
			},
			"parcels": rate_parcels,
			"calculate_quotes": True,
		}

		try:
			response = requests.post(
				SHIPPING_OPTIONS_URL,
				json=payload,
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json", "Content-Type": "application/json"},
			)

			response_data = response.json()

			if errors := response_data.get("errors"):
				frappe.throw(self.format_api_errors(errors), title=_("SendCloud"))

			if "data" not in response_data or not response_data["data"]:
				frappe.throw(_("No shipping options found for this destination."), title=_("SendCloud"))

			available_services = []
			for service in response_data["data"]:
				available_service = self.get_service_dict(service, parcels, multicollo)
				available_services.append(available_service)

			return available_services
		except frappe.ValidationError:
			raise
		except Exception:
			show_error_alert("fetching SendCloud prices")

	def get_rate_parcel(self, parcel):
		"""Return the parcel as needed for fetching shipping options."""
		rate_parcel = {"weight": {"value": flt(parcel.get("weight", 0), WEIGHT_DECIMALS), "unit": "kg"}}

		length, width, height = parcel.get("length", 0), parcel.get("width", 0), parcel.get("height", 0)
		if length > 0 and width > 0 and height > 0:
			rate_parcel["dimensions"] = {"length": length, "width": width, "height": height, "unit": "cm"}

		return rate_parcel

	def create_shipment(
		self,
		shipment,
		pickup_address,
		pickup_contact,
		delivery_address,
		delivery_contact,
		service_info,
		shipment_parcel,
		delivery_company_name=None,
		delivery_notes=None,
	):
		if not self.enabled or not self.api_key or not self.api_secret:
			return []

		parcels = []
		index = 0
		for parcel in json.loads(shipment_parcel):
			self.warn_partial_dimensions(parcel)
			for _parcel in range(parcel.get("count", 1)):
				index += 1
				parcels.append(self.get_parcel(parcel, shipment, index))

		house_number, address = self.extract_house_number(pickup_address.address_line1)

		delivery_label_company_name = delivery_address.address_title
		if self.use_party_name_as_company_name and delivery_company_name:
			delivery_label_company_name = delivery_company_name

		payload = {
			"parcels": parcels,
			"to_address": {
				"company_name": delivery_label_company_name,
				"name": f"{delivery_contact.first_name} {delivery_contact.last_name}",
				"address_line_1": delivery_address.address_line1,
				"postal_code": delivery_address.pincode,
				"city": delivery_address.city,
				"country_code": delivery_address.country_code.upper(),
				"phone_number": delivery_contact.phone,
				"email": delivery_contact.email_id,
			},
			"from_address": {
				"name": f"{pickup_contact.first_name} {pickup_contact.last_name}",
				"company_name": pickup_address.address_title,
				"address_line_1": address
				or pickup_address.address_line1,  # Using original address if parsing fails
				"house_number": house_number
				or " ",  # API requires a house number. If None, we use a U+200A HAIR SPACE to bypass validation without displaying a number
				"postal_code": pickup_address.pincode,
				"city": pickup_address.city,
				"country_code": pickup_address.country_code.upper(),
				"phone_number": pickup_contact.phone,
				"email": pickup_contact.email_id,
			},
			"ship_with": {
				"type": "shipping_option_code",
				"properties": {
					"shipping_option_code": service_info["service_id"],
				},
			},
		}

		if service_info.get("export_documents"):
			# We don't know which goods are in which parcel. Without multicollo, each parcel would be
			# a separate shipment that needs its own customs documents with exactly its contents.
			if len(parcels) > 1 and not service_info.get("multicollo"):
				frappe.throw(
					_(
						"This shipment needs customs documents. For several parcels, please enable Multicollo in the SendCloud settings."
					),
					title=_("SendCloud"),
				)

			customs_information, parcel_items = self.get_customs_data(
				shipment, delivery_notes, delivery_address.country_code.upper()
			)
			payload["customs_information"] = customs_information
			# One customs declaration for the whole multicollo shipment, so all items go with the first parcel
			parcels[0]["parcel_items"] = parcel_items

		# Multicollo: all parcels are announced together as one shipment with the carrier.
		# Otherwise, each parcel is announced as a separate shipment.
		if len(parcels) > 1 and service_info.get("multicollo"):
			parcel_groups = [parcels]
		else:
			parcel_groups = [[parcel] for parcel in parcels]

		shipments_results = []
		failed_parcels = []

		for parcel_group in parcel_groups:
			payload_group = payload.copy()
			payload_group["parcels"] = parcel_group
			order_numbers = ", ".join(parcel["order_number"] for parcel in parcel_group)
			try:
				response = requests.post(
					SHIPMENTS_ANNOUNCE_URL,
					json=payload_group,
					auth=(self.api_key, self.api_secret),
				)
				response_data = response.json()
				if errors := response_data.get("errors"):
					failed_parcels.append((order_numbers, self.format_api_errors(errors)))
					continue

				parcels_data = response_data.get("data", {}).get("parcels", [])
				if not parcels_data:
					failed_parcels.append((order_numbers, _("No parcel data returned from SendCloud.")))
					continue

				for parcel_data in parcels_data:
					shipments_results.append(
						{
							"shipment_id": str(parcel_data["id"]),
							"awb_number": parcel_data.get("tracking_number", ""),
							"tracking_url": parcel_data.get("tracking_url", ""),
							"carrier": self.get_carrier(service_info["carrier"], post_or_get="post"),
							"carrier_service": service_info["service_name"],
							"shipment_amount": service_info["total_price"],
						}
					)
			except Exception:
				show_error_alert(f"creating SendCloud Shipment for parcels {order_numbers}")
				failed_parcels.append((order_numbers, _("Unexpected error. See Error Log.")))

		if len(shipments_results) == len(parcels):
			return {
				"service_provider": "SendCloud",
				"shipment_id": ", ".join(
					item["shipment_id"] for item in shipments_results if item.get("shipment_id")
				),
				"carrier": shipments_results[0]["carrier"],
				"carrier_service": shipments_results[0]["carrier_service"],
				"shipment_amount": service_info["total_price"],
				"awb_number": ", ".join(
					item["awb_number"] for item in shipments_results if item.get("awb_number")
				),
				"tracking_url": ", ".join(
					item["tracking_url"] for item in shipments_results if item.get("tracking_url")
				),
			}

		for order_number, reason in failed_parcels:
			frappe.msgprint(
				_("Error occurred while creating shipment for parcel {0}:").format(order_number)
				+ f"\n{reason}",
				indicator="red",
				alert=True,
			)

		if shipments_results:
			cancelled_ids = []
			cancel_failed = []
			for result in shipments_results:
				shipment_id = result["shipment_id"]
				success, detail = self.cancel_shipment(shipment_id)
				if success:
					cancelled_ids.append((shipment_id, detail))
				else:
					cancel_failed.append((shipment_id, detail))

			if cancelled_ids:
				cancelled_msg = ", ".join(
					f"{shipment_id} ({detail})" if detail == "queued" else shipment_id
					for shipment_id, detail in cancelled_ids
				)
				frappe.msgprint(
					_("Cancelled SendCloud shipment IDs: {0}").format(cancelled_msg),
					indicator="orange",
					alert=True,
				)
			if cancel_failed:
				failed_details = "\n".join(
					f"ID {shipment_id}: {error}" for shipment_id, error in cancel_failed
				)
				frappe.msgprint(
					_("Failed to cancel SendCloud shipment IDs (manual cleanup needed):")
					+ f"\n{failed_details}",
					indicator="red",
					alert=True,
				)

		return None

	def cancel_shipment(self, shipment_id):
		try:
			response = requests.post(
				f"{SHIPMENTS_URL}/{shipment_id}/cancel",
				auth=(self.api_key, self.api_secret),
			)
		except Exception:
			return False, _("Request failed")

		if response.status_code not in (200, 202):
			try:
				response_data = response.json()
			except ValueError:
				response_data = None
			if response_data and (errors := response_data.get("errors")):
				return False, self.format_api_errors(errors)
			body = (response.text or "")[:200]
			return False, _("Unexpected response (HTTP {0}): {1}").format(response.status_code, body)

		try:
			response_data = response.json()
		except ValueError:
			body = (response.text or "")[:200]
			return False, _("Invalid JSON response (HTTP {0}): {1}").format(response.status_code, body)

		if errors := response_data.get("errors"):
			return False, self.format_api_errors(errors)

		status = response_data.get("data", {}).get("status")
		if status == "cancelled":
			return True, "cancelled"
		if status == "queued":
			return True, "queued"

		body = json.dumps(response_data)[:200]
		return False, _("Unexpected cancel response: {0}").format(body)

	def get_label(self, shipment_id):
		# Retrieve shipment label from SendCloud
		shipment_id_list = shipment_id.split(", ")
		label_urls = []

		for ship_id in shipment_id_list:
			try:
				response = requests.get(
					f"{LABELS_URL}/{ship_id}",
					auth=(self.api_key, self.api_secret),
					headers={"Accept": "application/json"},
				)
				response.raise_for_status()
				data = response.json()
				label_url = data.get("label", {}).get("label_printer")
				if label_url:
					label_urls.append(label_url)
				else:
					frappe.msgprint(
						msg=_(
							"Please make sure Shipment (ID: {0}), exists and is a complete Shipment on SendCloud."
						).format(ship_id),
						title=_("Label Not Found"),
					)
			except Exception:
				show_error_alert("printing SendCloud Label")

		return label_urls

	def get_customs_documents(self, shipment_id: str) -> list[tuple[str, int, bytes]]:
		"""Return the customs documents of the parcels, e.g. CN23 or commercial invoice.

		Each document is returned as (document type, parcel index, PDF content).
		"""
		documents = []
		for index, parcel_id in enumerate(shipment_id.split(", "), start=1):
			try:
				response = requests.get(
					f"{PARCELS_URL}/{parcel_id}",
					auth=(self.api_key, self.api_secret),
					headers={"Accept": "application/json"},
				)
				response.raise_for_status()
				for document in response.json()["parcel"]["documents"]:
					if document["type"] == "label":
						continue

					pdf = requests.get(
						document["link"],
						auth=(self.api_key, self.api_secret),
						headers={"Accept": "application/pdf"},
					)
					pdf.raise_for_status()
					documents.append((document["type"], index, pdf.content))
			except Exception:
				show_error_alert("downloading SendCloud customs documents")

		return documents

	def download_label(self, label_url: str):
		"""Download label from SendCloud."""
		try:
			resp = requests.get(label_url, auth=(self.api_key, self.api_secret))
			resp.raise_for_status()
			return resp.content
		except HTTPError:
			frappe.msgprint(
				_("An error occurred while downloading label from SendCloud"), indicator="orange", alert=True
			)

	def get_tracking_data(self, shipment_id):
		# return SendCloud tracking data
		shipment_id_list = shipment_id.split(", ")
		awb_number, tracking_status, tracking_urls = [], [], []

		for ship_id in shipment_id_list:
			try:
				response = requests.get(
					f"{PARCELS_URL}/{ship_id}",
					auth=(self.api_key, self.api_secret),
					headers={"Accept": "application/json"},
				)
				response.raise_for_status()
				tracking_data = response.json()
			except Exception:
				show_error_alert("updating SendCloud Shipment")
				continue

			parcel_data = tracking_data.get("parcel", {})

			tracking_url = parcel_data.get("tracking_url")
			if tracking_url:
				tracking_urls.append(tracking_url)

			tracking_number = parcel_data.get("tracking_number")
			if tracking_number:
				awb_number.append(tracking_number)

			status_message = parcel_data.get("status", {}).get("message")
			if status_message:
				tracking_status.append(status_message)

		return {
			"awb_number": ", ".join(awb_number),
			"tracking_status": ", ".join(tracking_status),
			"tracking_status_info": ", ".join(tracking_status),
			"tracking_url": ", ".join(tracking_urls),
		}

	def total_parcel_price(self, parcel_price, parcels: list[dict]):
		count = 0
		for parcel in parcels:
			count += parcel.get("count")
		return flt(parcel_price) * count

	def get_service_dict(self, service, parcels: list[dict], multicollo: bool = False):
		"""Returns a dictionary with service info."""
		available_service = frappe._dict()
		available_service.service_provider = "SendCloud"
		available_service.carrier = service["carrier"]["name"]
		available_service.service_name = service["name"]
		available_service.service_id = service["code"]
		available_service.multicollo = multicollo
		available_service.export_documents = (service.get("requirements") or {}).get("export_documents")

		quotes = service.get("quotes", [])
		if quotes:
			price_data = quotes[0].get("price", {}).get("total", {})
			if multicollo:
				# One quote per parcel
				available_service.total_price = sum(flt(quote["price"]["total"]["value"]) for quote in quotes)
			else:
				# Quote for the largest parcel, so this is an estimate if the parcels differ
				available_service.total_price = self.total_parcel_price(
					float(price_data.get("value", 0)), parcels
				)
			available_service.currency = price_data.get("currency")
		else:
			quote_error = service.get("quote_error") or {}
			available_service.quote_error_title = quote_error.get("title")
			available_service.quote_error_description = quote_error.get("description")

		return available_service

	def get_carrier(self, carrier_name, post_or_get=None):
		# make 'sendcloud' => 'SendCloud' while displaying rates
		# reverse the same while creating shipment
		if carrier_name in ("sendcloud", "SendCloud"):
			return "SendCloud" if post_or_get == "get" else "sendcloud"
		else:
			return carrier_name.upper() if post_or_get == "get" else carrier_name.lower()

	def get_parcel(self, parcel, shipment, index):
		data = {
			"weight": {"value": flt(parcel.get("weight", 0), WEIGHT_DECIMALS), "unit": "kg"},
			"order_number": f"{shipment}-{index}",
		}

		length = parcel.get("length", 0)
		width = parcel.get("width", 0)
		height = parcel.get("height", 0)

		if length > 0 and width > 0 and height > 0:
			data["dimensions"] = {
				"length": length,
				"width": width,
				"height": height,
				"unit": "cm",
			}

		return data

	def get_customs_data(self, shipment: str, delivery_notes: list[str] | None, receiver_country_code: str):
		"""Return customs information and parcel items, built from the Delivery Notes of the Shipment."""
		if not delivery_notes:
			frappe.throw(
				_("This shipment needs customs documents. Please add the Delivery Notes to the Shipment."),
				title=_("SendCloud"),
			)

		delivery_note_rows = frappe.get_all(
			"Delivery Note",
			filters={"name": ["in", delivery_notes]},
			fields=["name", "company", "currency", "tax_id", "is_return", "posting_date"],
			order_by="name",
		)
		first_delivery_note = delivery_note_rows[0]
		if len({row.currency for row in delivery_note_rows}) > 1:
			frappe.throw(_("All Delivery Notes of a shipment need the same currency."), title=_("SendCloud"))
		if any(row.is_return for row in delivery_note_rows):
			frappe.throw(
				_("Return Delivery Notes are not supported for shipments with customs documents yet."),
				title=_("SendCloud"),
			)

		items = frappe.get_all(
			"Delivery Note Item",
			filters={"parenttype": "Delivery Note", "parent": ["in", delivery_notes]},
			fields=[
				"name",
				"item_code",
				"item_name",
				"stock_qty",
				"net_amount",
				"weight_per_unit",
				"weight_uom",
				"item_code.customs_tariff_number",
				"item_code.country_of_origin",
			],
			order_by="parent, idx",
		)
		country_codes = dict(frappe.get_all("Country", fields=["name", "code"], as_list=True))

		company = frappe.db.get_value(
			"Company", first_delivery_note.company, ["tax_id", "eori_number", "country"], as_dict=True
		)

		missing_data = []
		if not company.eori_number:
			missing_data.append(_("Company {0}: EORI Number").format(first_delivery_note.company))
		# SendCloud requires the sender's VAT number for commercial exports. We always declare a
		# commercial export type (B2B or B2C).
		if not company.tax_id:
			missing_data.append(_("Company {0}: Tax ID").format(first_delivery_note.company))

		parcel_items = []
		for item in items:
			# Zero if the weight or the conversion factor to kg is missing
			weight_per_unit_in_kg = flt(item.weight_per_unit) * flt(
				get_uom_conv_factor(item.weight_uom, "Kg")
			)

			missing_fields = [
				label
				for label, value in (
					(_("Customs Tariff Number"), item.customs_tariff_number),
					(_("Country of Origin"), item.country_of_origin),
					(_("Weight Per Unit"), weight_per_unit_in_kg),
				)
				if not value
			]
			if missing_fields:
				missing_data.append(_("Item {0}: {1}").format(item.item_code, ", ".join(missing_fields)))
				continue

			quantity = item.stock_qty
			total_amount = item.net_amount
			if not quantity.is_integer():
				# SendCloud only accepts whole quantities, so declare the row as one unit
				weight_per_unit_in_kg *= quantity
				quantity = 1

			parcel_items.append(
				{
					"item_id": item.name,
					"sku": item.item_code,
					"description": item.item_name[:255],
					"quantity": int(quantity),
					"weight": {"value": flt(weight_per_unit_in_kg, WEIGHT_DECIMALS), "unit": "kg"},
					"price": {
						"value": str(flt(total_amount / quantity, CURRENCY_DECIMALS)),
						"currency": first_delivery_note.currency,
					},
					"hs_code": item.customs_tariff_number,
					"origin_country": country_codes[item.country_of_origin].upper(),
				}
			)

		if missing_data:
			frappe.throw(
				_("This shipment needs customs documents, but some data is missing:")
				+ "<br>"
				+ "<br>".join(missing_data),
				title=_("Missing Customs Data"),
			)

		shipment_type = frappe.db.get_value("Shipment", shipment, "shipment_type")
		if shipment_type == "Documents":
			export_reason = "documents"
		else:
			export_reason = "commercial_goods"

		sender_country_code = country_codes[company.country].upper()
		sender_tax_numbers = [
			{"name": "EORI", "country_code": sender_country_code, "value": company.eori_number},
			{"name": "VAT", "country_code": sender_country_code, "value": company.tax_id},
		]

		receiver_tax_numbers = []
		if first_delivery_note.tax_id:
			receiver_tax_numbers.append(
				{"name": "VAT", "country_code": receiver_country_code, "value": first_delivery_note.tax_id}
			)

		customs_information = {
			# The commercial invoice is created by SendCloud or the carrier. It refers to the Delivery Note,
			# because the Sales Invoice is often created after shipping.
			"invoice_number": first_delivery_note.name,
			"invoice_date": str(first_delivery_note.posting_date),
			"export_reason": export_reason,
			"export_type": "commercial_b2b" if first_delivery_note.tax_id else "commercial_b2c",
			"tax_numbers": {
				"sender": sender_tax_numbers,
				"receiver": receiver_tax_numbers,
				"importer_of_record": [],
			},
		}

		return customs_information, parcel_items

	def extract_house_number(self, address):
		pattern = r"\b\d+[/-]?\w*(?:-\d+\w*)?\b"
		match = re.search(pattern, address)
		if match:
			house_number = match.group(0)
			cleaned_address = re.sub(pattern, "", address).strip()
			return house_number, cleaned_address
		else:
			return None, None

	def warn_partial_dimensions(self, parcel):
		dimensions = [parcel.get("length", 0), parcel.get("width", 0), parcel.get("height", 0)]
		if any(dim > 0 for dim in dimensions) and not all(dim > 0 for dim in dimensions):
			frappe.msgprint(
				_(
					"SendCloud ignores incomplete parcel dimensions; provide length, width, and height or leave all empty."
				),
				indicator="orange",
				alert=True,
			)

	def format_api_errors(self, errors):
		return "\n".join(
			f"Field: {(err.get('source') or {}).get('pointer', 'N/A')}, "
			+ f"Code: {err.get('code', 'N/A')}, "
			+ f"Detail: {err.get('detail', 'N/A')}"
			for err in errors
		)
