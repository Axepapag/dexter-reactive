from __future__ import annotations

from typing import Any, Dict, List
from datetime import date

from .base import SkillError

class OutreachEmailDrafter:
    name = "outreach_email_drafter"
    description = "Drafts compliant outreach emails (short, personalized, includes opt-out language)."

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "recipient_name": {"type": "string"},
                "business_name": {"type": "string"},
                "business_type": {"type": "string", "description": "e.g., roofing company, med spa"},
                "city": {"type": "string"},
                "site_issue_bullets": {"type": "array", "items": {"type": "string"}, "description": "2-4 quick observations"},
                "offer": {"type": "string", "description": "Your offer in one sentence"},
                "sender_name": {"type": "string"},
                "sender_company": {"type": "string"},
                "sender_contact": {"type": "string", "description": "Phone or reply-to"},
                "compliance_mode": {"type": "string", "enum": ["us_cold_email_basic", "permission_based"], "default": "us_cold_email_basic"},
                "opt_out_instruction": {"type": "string", "default": "Reply STOP and I won't email again."},
                "tone": {"type": "string", "enum": ["friendly", "direct", "formal"], "default": "direct"},
            },
            "required": ["business_name", "business_type", "offer", "sender_name", "sender_contact"],
            "additionalProperties": False,
        }

    def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        biz = args["business_name"].strip()
        biz_type = args["business_type"].strip()
        offer = args["offer"].strip()
        sender = args["sender_name"].strip()
        sender_company = (args.get("sender_company") or "").strip()
        sender_contact = args["sender_contact"].strip()

        if not biz or not biz_type or not offer or not sender or not sender_contact:
            raise SkillError("Missing required fields")

        recipient = (args.get("recipient_name") or "").strip()
        city = (args.get("city") or "").strip()
        bullets: List[str] = [b.strip() for b in (args.get("site_issue_bullets") or []) if b and b.strip()][:5]
        tone = args.get("tone", "direct")
        opt_out = (args.get("opt_out_instruction") or "Reply STOP and I won't email again.").strip()

        subj_bits = [biz]
        if city:
            subj_bits.append(city)
        subject = " — ".join(subj_bits) + " quick idea"

        greet = f"Hi {recipient}," if recipient else "Hi there,"
        loc_line = f" ({city})" if city else ""
        opener = f"I took a quick look at {biz}{loc_line} and noticed a couple easy wins for a {biz_type} site."

        if tone == "friendly":
            opener = f"I was checking out {biz}{loc_line} and saw a few quick wins that could help a {biz_type} like yours."
        elif tone == "formal":
            opener = f"I reviewed {biz}{loc_line} and identified a few actionable opportunities for a {biz_type} website."

        bullet_text = ""
        if bullets:
            bullet_text = "\n".join([f"- {b}" for b in bullets])
        else:
            bullet_text = "- Your primary CTA could be clearer above the fold\n- A few SEO basics (title/meta/H1) look improvable\n- Adding reviews/case studies on the homepage would boost trust"

        body = (
            f"{greet}\n\n"
            f"{opener}\n\n"
            f"{bullet_text}\n\n"
            f"{offer}\n\n"
            f"If it's helpful, I can send a 5-minute walkthrough and the exact changes I'd make. Want that?\n\n"
            f"— {sender}"
        )

        if sender_company:
            body += f"\n{sender_company}"
        body += f"\n{sender_contact}"

        # Compliance footer (basic)
        footer = f"\n\n{opt_out}"
        body += footer

        return {
            "subject": subject,
            "body": body,
            "notes": {
                "includes_opt_out": True,
                "recommended_sending": {
                    "max_emails_per_day_per_domain": 30,
                    "min_seconds_between_sends": 45,
                    "followup_count": 2,
                    "followup_spacing_days": [3, 7],
                }
            }
        }

SKILL = OutreachEmailDrafter()
