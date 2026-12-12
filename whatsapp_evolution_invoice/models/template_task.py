import logging
from datetime import datetime, time, timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class ResCompany(models.Model):
    _inherit = "res.company"

    evo_task_notify_user_ids = fields.Many2many(
        "res.users", "evo_company_task_notify_user_rel", "company_id", "user_id",
        string="Extra Task Recipients",
        help="Also receive task WhatsApp notifications (e.g. the office owner), "
             "in addition to the project manager and the assignees.",
    )


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    evo_task_deadline_days = fields.Integer(
        string="Days before deadline", config_parameter="evo_whatsapp.task_deadline_days",
        default=3,
    )
    evo_task_notify_user_ids = fields.Many2many(
        related="company_id.evo_task_notify_user_ids", readonly=False,
    )


class EvoWhatsappTemplate(models.Model):
    _inherit = "evo.whatsapp.template"

    recipient_type = fields.Selection(
        selection_add=[("task_team", "Task team (project manager + assignees + extra recipients)")],
        ondelete={"task_team": "set default"},
    )
    trigger = fields.Selection(
        selection_add=[
            ("task_deadline", "Task deadline (Deadline - days in Settings)"),
            ("task_stage", "When the task reaches a stage"),
        ],
        ondelete={"task_deadline": "set default", "task_stage": "set default"},
    )
    task_stage_ids = fields.Many2many(
        "project.task.type", "evo_whatsapp_template_task_stage_rel", "template_id", "stage_id",
        string="Task Stages",
    )

    @api.model
    def _evo_seed_task_stages(self):
        """Link the default stage templates to the matching task stages, by name.
        Never overrides stages already chosen by the user."""
        stage_names = {
            "evo_template_task_in_progress": ["In Progress", "قيد التنفيذ"],
            "evo_template_task_done": ["Done", "منتهية"],
        }
        Stage = self.env["project.task.type"].sudo().with_context(active_test=False)
        for xmlid, names in stage_names.items():
            tmpl = self.env.ref(f"whatsapp_evolution_invoice.{xmlid}", raise_if_not_found=False)
            if not tmpl or tmpl.task_stage_ids:
                continue
            domain = ["|"] * (len(names) - 1) + [("name", "=ilike", n) for n in names]
            stages = Stage.search(domain)
            if stages:
                tmpl.sudo().task_stage_ids = [(6, 0, stages.ids)]

    def _run_trigger(self):
        if self.trigger != "task_deadline" or self.model != "project.task":
            return super()._run_trigger()
        days = int(self.env["evo.whatsapp.message"]._get_param("task_deadline_days", 3) or 0)
        today = fields.Date.context_today(self)
        # Deadline in [today, today + days]: open tasks only, no flood of overdue ones.
        start = datetime.combine(today, time.min)
        end = datetime.combine(today + timedelta(days=max(days, 0)), time.max)
        # Stages that send the "Task completed" message count as finished: moving a
        # task there does not close it in Odoo when the stage is not folded.
        done_tmpl = self.env.ref(
            "whatsapp_evolution_invoice.evo_template_task_done", raise_if_not_found=False
        )
        done_stages = done_tmpl.sudo().task_stage_ids if done_tmpl else self.env["project.task.type"]
        tasks = self.env["project.task"].sudo().search([
            ("date_deadline", ">=", start),
            ("date_deadline", "<=", end),
            ("is_closed", "=", False),
            ("stage_id.fold", "=", False),
            ("stage_id", "not in", done_stages.ids),
        ])
        # Once per task per deadline: changing the deadline re-arms the reminder.
        self._enqueue_for(
            tasks, dedupe=lambda t: f"dl{self.id}:{t.id}:{fields.Datetime.to_string(t.date_deadline)}"
        )


class EvoWhatsappMessage(models.Model):
    _inherit = "evo.whatsapp.message"

    @api.model
    def _evo_recipients(self, record, recipient_type="record", user_field=None, fixed_numbers=None):
        if recipient_type != "task_team":
            return super()._evo_recipients(record, recipient_type, user_field, fixed_numbers)
        users = self.env["res.users"]
        if "project_id" in record._fields:
            users |= record.project_id.user_id
        if "user_ids" in record._fields:
            users |= record.user_ids
        company = record.company_id if "company_id" in record._fields and record.company_id \
            else self.env.company
        users |= company.sudo().evo_task_notify_user_ids
        return [(u.name, self._evo_phone_of(u)) for u in users]


class ProjectTask(models.Model):
    _inherit = "project.task"

    @api.model_create_multi
    def create(self, vals_list):
        tasks = super().create(vals_list)
        tasks._evo_stage_trigger()
        return tasks

    def write(self, vals):
        res = super().write(vals)
        if "stage_id" in vals:
            self._evo_stage_trigger()
        return res

    def _evo_stage_trigger(self):
        tasks = self.filtered("stage_id")
        if not tasks:
            return
        templates = self.env["evo.whatsapp.template"].sudo().search([
            ("trigger", "=", "task_stage"),
            ("model", "=", "project.task"),
            ("task_stage_ids", "in", tasks.stage_id.ids),
        ])
        for tmpl in templates:
            targets = tasks.filtered(lambda t, tp=tmpl: t.stage_id in tp.task_stage_ids)
            # Once per task per stage: moving back and forth does not spam the team.
            # A broken template must never block moving the task.
            try:
                with self.env.cr.savepoint():
                    tmpl._enqueue_for(
                        targets, dedupe=lambda t, tp=tmpl: f"tstg{tp.id}:{t.id}:{t.stage_id.id}"
                    )
            except Exception:
                _logger.exception("WhatsApp task stage notification failed: %s", tmpl.name)
