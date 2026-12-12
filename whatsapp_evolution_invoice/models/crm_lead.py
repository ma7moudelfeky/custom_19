import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

DEFAULT_NEW_LEAD_MESSAGE = """🆕 عميل محتمل جديد
العنوان: {{ object.name }}
العميل: {{ object.partner_name or object.contact_name or object.partner_id.name or '-' }}
الهاتف: {{ object.phone or '-' }}
البريد: {{ object.email_from or '-' }}
المسئول: {{ object.user_id.name or '-' }}"""


class ResCompany(models.Model):
    _inherit = "res.company"

    evo_lead_notify_user_ids = fields.Many2many(
        "res.users", "evo_company_lead_notify_user_rel", "company_id", "user_id",
        string="New Lead Recipients",
        help="These users receive a WhatsApp message whenever a lead is created.",
    )
    evo_lead_notify_message = fields.Text(
        string="New Lead Message", default=DEFAULT_NEW_LEAD_MESSAGE,
        help="Placeholders like {{ object.name }} are filled from the new lead.",
    )


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    evo_lead_notify_user_ids = fields.Many2many(
        related="company_id.evo_lead_notify_user_ids", readonly=False,
    )
    evo_lead_notify_message = fields.Text(
        related="company_id.evo_lead_notify_message", readonly=False,
    )


class CrmLead(models.Model):
    _inherit = "crm.lead"

    @api.model_create_multi
    def create(self, vals_list):
        leads = super().create(vals_list)
        leads._evo_stage_trigger()
        leads._evo_new_lead_notify()
        return leads

    def write(self, vals):
        res = super().write(vals)
        if "stage_id" in vals:
            self._evo_stage_trigger()
        return res

    def _evo_stage_trigger(self):
        leads = self.filtered("stage_id")
        if not leads:
            return
        templates = self.env["evo.whatsapp.template"].sudo().search([
            ("trigger", "=", "crm_stage"),
            ("model", "=", "crm.lead"),
            ("stage_ids", "in", leads.stage_id.ids),
        ])
        for tmpl in templates:
            targets = leads.filtered(lambda lead, t=tmpl: lead.stage_id in t.stage_ids)
            # Once per lead per stage: moving back and forth does not spam the customer.
            tmpl._enqueue_for(
                targets, dedupe=lambda lead, t=tmpl: f"stg{t.id}:{lead.id}:{lead.stage_id.id}"
            )

    def _evo_new_lead_notify(self):
        """WhatsApp the users chosen in Settings that a lead was created.
        Never blocks creating the lead."""
        for company in self.company_id | self.env.company:
            leads = self.filtered(
                lambda lead, c=company: (lead.company_id or self.env.company) == c
            )
            company = company.sudo()
            users = company.evo_lead_notify_user_ids
            message = company.evo_lead_notify_message
            if not leads or not users or not message:
                continue
            try:
                with self.env.cr.savepoint():
                    # Rendered as superuser: only admins can edit the message in Settings.
                    bodies = self.env["evo.whatsapp.template"].sudo()._render_template(
                        message, "crm.lead", leads.ids, engine="inline_template"
                    )
                    # Only the chosen users: "fixed" with no numbers adds no contact.
                    self.env["evo.whatsapp.message"].sudo()._evo_enqueue(
                        leads, bodies=bodies, recipient_type="fixed", fixed_numbers=False,
                        extra_users=users, dedupe=lambda lead: f"newlead:{lead.id}",
                    )
            except Exception:
                _logger.exception("WhatsApp new-lead notification failed (company %s)",
                                  company.name)
