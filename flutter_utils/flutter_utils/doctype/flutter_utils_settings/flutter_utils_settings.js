function update_mobile_gateways(frm) {
	const meta = "WhatsApp (Meta Cloud API)";
	const gateways = ["", "Twilio", "UltraMsg"];
	if (frm.doc.enable_whatsapp_otp && frm.doc.__onload?.has_whatsapp) {
		gateways.push(meta);
	} else if (frm.doc.sms_gateway === meta) {
		frm.set_value("sms_gateway", "");
	}
	frm.set_df_property("sms_gateway", "options", gateways.join("\n"));
}

frappe.ui.form.on("Flutter Utils Settings", {
	refresh: update_mobile_gateways,
	enable_whatsapp_otp: update_mobile_gateways,
	setup(frm) {
		frm.set_query("whatsapp_account", () => ({
			filters: { disabled: 0, status: "Active" },
		}));
		frm.set_query("whatsapp_otp_template", () => ({
			filters: {
				whatsapp_account: frm.doc.whatsapp_account,
				template_type: "Authentication",
				status: "Approved",
			},
		}));
	},
	whatsapp_account(frm) {
		frm.set_value("whatsapp_otp_template", null);
	},
	test_firebase_connection(frm) {
		frm.call("test_firebase_connection").then((r) => {
			if (r.message?.message) {
				frappe.msgprint(r.message.message);
			}
		});
	},
	send_test_message(frm) {
		const channel = frm.doc.enable_mobile_otp ? "mobile" : "email";
		const fieldLabel = channel === "mobile" ? "recipient mobile number" : "recipient email";

		frappe.prompt(
			[
				{
					fieldname: "recipient",
					fieldtype: "Data",
					label: fieldLabel,
					reqd: 1,
				},
			],
			(values) => {
				frm.call("send_test_message", {
					channel,
					recipient: values.recipient,
				}).then((r) => {
					if (r.message?.message) {
						frappe.msgprint(r.message.message);
					}
				});
			},
			"Send Test Message",
			"Send"
		);
	},
});
