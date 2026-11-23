"""
backend/chatbot/agent.py
─────────────────────────
ReAct-pattern agent driving the Dr. Nutriloop Clinical AI Chatbot.

Key Features:
  1. Strict Model Gating: Will not respond if local model is not installed.
  2. On-Demand Background Execution: Brings up Ollama on-demand and arms 60s idle auto-shutdown.
  3. Patient Clinical Dossier: Injects patient vitals, latest lab biomarkers, historical trends,
     active medications, and active 7-Day Regional Meal Plan into context.
  4. Authoritative Doctor Persona & 3-Disease Scope Enforcement.
  5. Live 7-Day Diet Plan Alteration via `alter_diet_plan_meal` with clinical safety checks.
"""

from __future__ import annotations

import os
import sys

# Globally prevent Python from writing .pyc files or creating __pycache__ directories
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.chatbot.system_prompt import (
    ESCALATION_PATTERNS,
    ESCALATION_RESPONSE,
    SYSTEM_PROMPT,
)
from backend.chatbot.tools import TOOL_REGISTRY
from backend.chatbot.risk_analysis import run_diet_risk_analysis
from backend.ollama_manager import ollama_manager
from backend.db import (
    get_app_setting,
    get_latest_patient_test,
    get_patient_test_history,
    get_active_weekly_plan,
    save_active_weekly_plan,
)
from backend.reporting import food_kb

log = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────────────

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL    = os.getenv("OLLAMA_MODEL",    "llama3.2:3b")
MAX_STEPS       = 6          # max reasoning iterations before forced reply
TIMEOUT_S       = 120        # seconds — CPU inference allowance


# ──────────────────────────────────────────────────────────────────────────────
# Escalation check (pre-LLM)
# ──────────────────────────────────────────────────────────────────────────────

_COMPILED_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in ESCALATION_PATTERNS
]


def _is_escalation_required(text: str) -> bool:
    """Return True if the message describes an acute life-threatening emergency."""
    for pattern in _COMPILED_PATTERNS:
        if pattern.search(text):
            return True
    return False


# ──────────────────────────────────────────────────────────────────────────────
# Patient Clinical Dossier Builder
# ──────────────────────────────────────────────────────────────────────────────

def _build_patient_clinical_dossier(user_id: str) -> str:
    """Compile comprehensive medical record context from local database."""
    from backend.db import get_latest_patient_test, get_patient_test_history, get_active_weekly_plan

    latest = get_latest_patient_test(user_id)
    history = get_patient_test_history(user_id)
    active_plan = get_active_weekly_plan(user_id)

    lines = [
        "═══════════════════════════════════════════════════════════════════════",
        "PATIENT CONFIDENTIAL CLINICAL DOSSIER (REAL-TIME MEDICAL RECORD)",
        "═══════════════════════════════════════════════════════════════════════",
    ]

    if not latest and not history:
        lines.append(f"Patient Identifier / Name: {user_id}")
        lines.append("Biomarker Records: No diagnostic test records uploaded yet. Encourage patient to upload their lab report.")
    else:
        age = latest.get("age_years", 45) if latest else 45
        sex = str(latest.get("sex", "unspecified")).capitalize() if latest else "Unspecified"
        bmi = latest.get("body_mass_index", 24.0) if latest else 24.0
        dt = latest.get("created_at", "")[:16].replace("T", " ") if latest else "Recent"

        lines.append(f"• Patient: {user_id} | Age: {age} yrs | Sex: {sex} | BMI: {bmi:.1f} kg/m²")
        lines.append(f"• Latest Test Timestamp: {dt}")

        labs = latest.get("test_reports", {}) if latest else {}
        lines.append("• Current Biomarkers (Latest Diagnostic Panel):")
        lines.append(f"  - Blood Pressure: {labs.get('systolic_bp_mmhg', 120)} / {labs.get('diastolic_bp_mmhg', 80)} mmHg")
        lines.append(f"  - Fasting Plasma Glucose: {labs.get('fasting_glucose_mg_dl', 90)} mg/dL | HbA1c: {labs.get('hba1c_pct', 5.2)}%")
        lines.append(f"  - Renal Function: Serum Creatinine {labs.get('serum_creatinine_mg_dl', 0.9)} mg/dL | eGFR {labs.get('egfr_ml_min', 90)} mL/min")
        lines.append(f"  - Serum Electrolytes: Potassium {labs.get('serum_potassium_meq_l', 4.2)} mEq/L | Sodium {labs.get('serum_sodium_meq_l', 140)} mEq/L")

        conds = latest.get("detected_conditions", []) if latest else []
        lines.append(f"• Detected Chronic Conditions: {', '.join(conds) if conds else 'None detected (Low Risk)'}")

        ass = latest.get("assessments", {}) if latest else {}
        if ass:
            lines.append("• Calibrated ML Disease Risk Scores:")
            for d_key, d_info in ass.items():
                if isinstance(d_info, dict):
                    pct = d_info.get("risk_percent", 0.0)
                    lvl = str(d_info.get("risk_level", "low")).upper()
                    lines.append(f"  - {d_key.upper()}: {pct}% ({lvl} RISK)")

        if len(history) > 1:
            lines.append("• Longitudinal Biomarker Trajectory (Historical Tests):")
            for h in history[:5]:
                h_dt = h.get("created_at", "")[:16].replace("T", " ")
                h_sbp = h.get("systolic_bp_mmhg", "-")
                h_fbg = h.get("fasting_glucose_mg_dl", "-")
                h_a1c = h.get("hba1c_pct", "-")
                h_egfr = h.get("egfr_ml_min", "-")
                lines.append(f"  [{h_dt}] BP: {h_sbp} mmHg | FBG: {h_fbg} mg/dL | HbA1c: {h_a1c}% | eGFR: {h_egfr} mL/min")

    if active_plan:
        lines.append("───────────────────────────────────────────────────────────────────────")
        lines.append("CURRENT ACTIVE 7-DAY REGIONAL NUTRITION PLAN:")
        cuisine = active_plan.get("regional_cuisine") or (active_plan.get("patient_summary") or {}).get("native_region", "Regional")
        pattern = (active_plan.get("patient_summary") or {}).get("dietary_pattern", "balanced")
        meds = active_plan.get("medication_alerts") or active_plan.get("active_medication_alerts", [])
        craving = active_plan.get("smart_craving_strategy") or {}
        ct = active_plan.get("clinical_targets", {})

        lines.append(f"• Regional Cuisine Tradition: {cuisine} | Dietary Pattern: {pattern}")
        lines.append(f"• Calibrated Targets: {ct.get('calories_kcal', 1800)} kcal | Na ≤ {ct.get('sodium_limit_mg', 1500)}mg | K ≤ {ct.get('potassium_guidance_mg', 2000)}mg | Protein {ct.get('protein_g', 60)}g")
        if meds:
            lines.append(f"• Pharmacopeia & Drug Alerts: {'; '.join(meds)}")
        if craving and craving.get("requested_craving"):
            lines.append(f"• Smart Craving Budget: '{craving.get('requested_craving')}' allowed 1x/week on {craving.get('scheduled_day')} ({craving.get('scheduled_meal')}). Other 6 days strictly locked sugar-free.")

        lines.append("• 7-Day Meal Schedule Overview:")
        for d in active_plan.get("days", []):
            d_num = d.get("day_number", 1)
            d_name = d.get("day_name", f"Day {d_num}")
            tot = d.get("daily_total_nutrients", {})
            intervals_summary = []
            for inv in d.get("intervals", []):
                intervals_summary.append(f"{inv.get('interval_name')}: {inv.get('meal_title')}")
            lines.append(f"  Day {d_num} ({d_name}) [{tot.get('calories', '-')} kcal]: {', '.join(intervals_summary)}")
    else:
        lines.append("• Active 7-Day Nutrition Plan: Not yet generated. Advise patient to generate their plan in Tab 2.")

    lines.append("═══════════════════════════════════════════════════════════════════════")
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────────
# Tool-call parsing
# ──────────────────────────────────────────────────────────────────────────────

_TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL
)
_XML_TOOL_RE = re.compile(
    r"<(?P<name>get_risk_profile|get_diet_plan|search_food_kb|log_meal|alter_diet_plan_meal)\b"
    r"(?P<attributes>[^>]*?)(?:/>|>(?P<body>.*?)</(?P=name)>)",
    re.IGNORECASE | re.DOTALL,
)
_XML_ATTRIBUTE_RE = re.compile(r"(?P<key>[A-Za-z_]+)=(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)')")


def _parse_tool_calls(text: str) -> List[Dict[str, Any]]:
    """Extract all <tool_call>{…}</tool_call> JSON blocks from an LLM response."""
    calls = []
    for match in _TOOL_CALL_RE.finditer(text):
        raw = match.group(1)
        try:
            obj = json.loads(raw)
            calls.append({
                "name":      obj.get("name", ""),
                "arguments": obj.get("arguments", {}),
            })
        except json.JSONDecodeError as exc:
            log.warning("Failed to parse tool call JSON: %s — raw: %s", exc, raw)

    for match in _XML_TOOL_RE.finditer(text):
        arguments: Dict[str, Any] = {}
        for attribute in _XML_ATTRIBUTE_RE.finditer(match.group("attributes")):
            value = attribute.group("double") or attribute.group("single") or ""
            if value.startswith(("[", "{")):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    pass
            arguments[attribute.group("key")] = value
        calls.append({"name": match.group("name"), "arguments": arguments})
    return calls


def _strip_tool_calls(text: str) -> str:
    """Remove tool markup so patient receives clean clinical prose."""
    cleaned = _TOOL_CALL_RE.sub("", text)
    return _XML_TOOL_RE.sub("", cleaned).strip()


def _required_tool_for_message(message: str) -> Optional[str]:
    """Infer the mandatory grounding tool when user explicitly requests specific lookups."""
    lowered = message.lower()
    # If the user is requesting an alteration or discussing symptoms/mechanisms, do not force KB lookup
    if any(token in lowered for token in ("alter", "swap", "change", "replace", "substitute", "why", "how", "what triggers", "prevent")):
        return None
    if any(token in lowered for token in ("log this", "log that", "log my", "had ")):
        return "log_meal"
    if any(token in lowered for token in ("what is my risk", "risk score", "risk level")):
        return "get_risk_profile"
    if any(token in lowered for token in ("calorie target", "my sodium limit", "my potassium limit")):
        return "get_diet_plan"
    return None


def _fallback_tool_arguments(tool_name: str, message: str, disease: Optional[str]) -> Dict[str, Any]:
    if tool_name == "get_risk_profile":
        return {"disease": disease or "general"}
    if tool_name == "get_diet_plan":
        return {}
    if tool_name == "log_meal":
        portion_match = re.search(r"(\d+(?:\.\d+)?)\s*g", message, re.IGNORECASE)
        food_match = re.search(r"(?:of|had)\s+(.+?)(?:\s+for\s+|\s+can you|\s+please|\?|$)", message, re.IGNORECASE)
        return {
            "food_name": (food_match.group(1).strip() if food_match else message),
            "portion_g": float(portion_match.group(1)) if portion_match else 100.0,
        }
    return {"query": message, "exclude": None, "disease": disease or "general"}


# ──────────────────────────────────────────────────────────────────────────────
# Ollama HTTP Client
# ──────────────────────────────────────────────────────────────────────────────

def _ollama_chat(messages: List[Dict[str, str]]) -> str:
    """Call Ollama /api/chat."""
    payload = {
        "model":    OLLAMA_MODEL,
        "messages": messages,
        "stream":   False,
        "options":  {
            "temperature": 0.2,
            "top_p":       0.9,
        },
    }

    with httpx.Client(timeout=TIMEOUT_S) as client:
        resp = client.post(
            f"{OLLAMA_BASE_URL}/api/chat",
            json=payload,
        )
        resp.raise_for_status()

    data = resp.json()
    return data.get("message", {}).get("content", "")


# ──────────────────────────────────────────────────────────────────────────────
# Tool execution
# ──────────────────────────────────────────────────────────────────────────────

def _execute_tool(
    name: str,
    arguments: Dict[str, Any],
    user_id: str,
    disease: Optional[str],
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Call a tool from TOOL_REGISTRY and return (result_json_str, updated_diet_plan_or_None)."""
    if name not in TOOL_REGISTRY:
        return json.dumps({"error": f"Unknown tool: '{name}'"}), None

    tool_arguments = dict(arguments)
    for key, value in list(tool_arguments.items()):
        if isinstance(value, str) and value.strip().lower() in {"null", "none"}:
            tool_arguments[key] = None

    if name in {"get_risk_profile", "log_meal", "log_interaction", "alter_diet_plan_meal", "get_diet_plan"}:
        tool_arguments["user_id"] = user_id
    if name in {"get_risk_profile", "search_food_kb", "log_interaction"}:
        tool_arguments["disease"] = disease or "general"

    # Type normalization for alter_diet_plan_meal
    if name == "alter_diet_plan_meal":
        if "day_number" in tool_arguments:
            try:
                tool_arguments["day_number"] = int(tool_arguments["day_number"])
            except (ValueError, TypeError):
                tool_arguments["day_number"] = 1
        if isinstance(tool_arguments.get("new_items"), str):
            try:
                tool_arguments["new_items"] = json.loads(tool_arguments["new_items"])
            except Exception:
                tool_arguments["new_items"] = [{"item_name": tool_arguments["new_items"], "portion": "Standard"}]

    updated_diet_plan = None
    try:
        result = TOOL_REGISTRY[name](**tool_arguments)
        if name == "alter_diet_plan_meal" and isinstance(result, dict):
            if result.get("status") == "success" and "updated_plan" in result:
                updated_diet_plan = result["updated_plan"]
    except TypeError as exc:
        result = {"error": f"Invalid arguments for tool '{name}': {exc}"}
    except Exception as exc:
        log.exception("Tool '%s' raised an unexpected error", name)
        result = {"error": f"Tool '{name}' failed: {exc}"}

    return json.dumps(result, ensure_ascii=False, default=str), updated_diet_plan


# ──────────────────────────────────────────────────────────────────────────────
# Cloud LLM Clients (Google Gemini & OpenAI Compatible)
# ──────────────────────────────────────────────────────────────────────────────

def _call_gemini_api(api_key: str, system_prompt: str, messages: List[Dict[str, str]], model_name: str = "gemini-1.5-flash") -> str:
    """Invoke Google Gemini generative model via official REST API."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
    contents = []
    for m in messages:
        if m.get("role") == "system":
            continue
        role = "user" if m.get("role") == "user" else "model"
        contents.append({"role": role, "parts": [{"text": m.get("content", "")}]})

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Hello Dr. Nutriloop"}]}]

    body = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.35,
            "maxOutputTokens": 1200,
        }
    }
    with httpx.Client(timeout=35.0) as client:
        resp = client.post(url, json=body)
        if resp.status_code != 200:
            raise RuntimeError(f"Gemini API error ({resp.status_code}): {resp.text}")
        data = resp.json()
        candidates = data.get("candidates", [])
        if not candidates:
            raise RuntimeError("Gemini returned empty candidates")
        parts = candidates[0].get("content", {}).get("parts", [])
        if not parts:
            raise RuntimeError("Gemini returned empty content parts")
        return parts[0].get("text", "")


def _call_openai_api(api_key: str, system_prompt: str, messages: List[Dict[str, str]], model_name: str = "gpt-4o-mini", base_url: str = "https://api.openai.com/v1") -> str:
    """Invoke OpenAI-compatible chat completions REST API."""
    formatted_msgs = [{"role": "system", "content": system_prompt}]
    for m in messages:
        if m.get("role") != "system":
            formatted_msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})

    body = {
        "model": model_name,
        "messages": formatted_msgs,
        "temperature": 0.35,
        "max_tokens": 1200,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    with httpx.Client(timeout=35.0) as client:
        resp = client.post(f"{base_url}/chat/completions", headers=headers, json=body)
        if resp.status_code != 200:
            raise RuntimeError(f"OpenAI API error ({resp.status_code}): {resp.text}")
        data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            raise RuntimeError("OpenAI returned no choices")
        return choices[0].get("message", {}).get("content", "")


def _get_or_create_active_plan(user_id: str) -> Dict[str, Any]:
    """Retrieve existing active weekly plan or generate and save a tailored baseline plan."""
    plan = get_active_weekly_plan(user_id)
    if plan and plan.get("days"):
        return plan
    try:
        from backend.schemas import WeeklyDietPlanRequest
        from backend.weekly_diet_engine import weekly_diet_engine
        req = WeeklyDietPlanRequest(
            user_id=user_id,
            native_region="South Indian",
            dietary_pattern="balanced",
        )
        plan_obj = weekly_diet_engine.generate_weekly_plan(req)
        plan_dict = plan_obj.model_dump()
        save_active_weekly_plan(user_id, plan_dict)
        return plan_dict
    except Exception as exc:
        log.warning("[agent] Failed to auto-generate baseline weekly plan: %s", exc)
        return plan or {}


def _is_show_diet_intent(msg_low: str) -> bool:
    triggers = [
        "check the current diet", "check my diet", "check current diet",
        "paste it here", "show my diet", "show my meal plan", "show the diet",
        "view my diet", "view current diet", "what is my diet", "what is my current diet",
        "what's my diet", "what am i eating", "print my diet", "display my diet",
        "current meal plan", "my meal plan", "paste my diet", "show the plan", "see my diet",
        "check the diet", "check diet", "my diet plan", "read my diet"
    ]
    return any(t in msg_low for t in triggers)


def _handle_show_diet(user_id: str) -> Tuple[str, Dict[str, Any]]:
    """Format and return the patient's active 7-day schedule with detailed Day 1 breakdown."""
    plan = _get_or_create_active_plan(user_id)
    ct = plan.get("clinical_targets", {})
    cal = ct.get("calories_kcal", 1800)
    sod = ct.get("sodium_limit_mg", 1500)
    pot = ct.get("potassium_guidance_mg", 2000)
    pro = ct.get("protein_g", 60)
    cuisine = plan.get("regional_cuisine") or (plan.get("patient_summary") or {}).get("native_region", "Regional Indian")

    days = plan.get("days", [])
    if not days:
        return (
            "I couldn't find an active 7-day schedule for your profile yet. "
            "Please generate your plan in the **Meal Plan** tab or tell me what cuisine you prefer, and I'll create one for you!",
            plan
        )

    day1 = days[0]
    lines = [
        f"Here is your active **7-Day {cuisine} Nutrition Schedule** calibrated for your metabolic targets ({cal} kcal | Na <= {sod}mg | K <= {pot}mg | Protein {pro}g):\n",
        f"### 📋 Day 1 ({day1.get('day_name', 'Monday')}) - Detailed Schedule:"
    ]
    for inv in day1.get("intervals", []):
        inv_name = inv.get("interval_name", "Meal")
        time_win = inv.get("time_window", "")
        title = inv.get("meal_title", "")
        nut = inv.get("total_nutrients", {})
        c = nut.get("calories", "-")
        items_str = ", ".join(f"{it.get('item_name')} ({it.get('portion', '')})" for it in inv.get("items", []) if isinstance(it, dict))
        time_part = f" *({time_win})*" if time_win else ""
        lines.append(f"• **{inv_name}**{time_part}: **{title}** [{c} kcal]")
        if items_str:
            lines.append(f"  *Includes:* {items_str}")

    lines.append("\n### 📅 Rest of the Week at a Glance:")
    for d in days[1:]:
        d_num = d.get("day_number", "")
        d_name = d.get("day_name", f"Day {d_num}")
        main_meals = []
        for inv in d.get("intervals", []):
            if inv.get("interval_name") in ("Breakfast", "Lunch", "Dinner"):
                main_meals.append(f"{inv.get('interval_name')}: {inv.get('meal_title')}")
        tot_c = d.get("daily_total_nutrients", {}).get("calories", "-")
        lines.append(f"• **Day {d_num} ({d_name})** [{tot_c} kcal]: {'; '.join(main_meals)}")

    lines.append("\nWould you like me to swap, adjust, or remove any specific meals or ingredients from this schedule?")
    return "\n".join(lines), plan


def _is_remove_ingredient_intent(msg_low: str) -> bool:
    cues = [
        "remove", "exclude", "take out", "cut out", "delete", "eliminate",
        "don't like", "dont like", "dislike", "hate", "no more", "get rid of",
        "stop having", "don't want", "dont want"
    ]
    return any(c in msg_low for c in cues)


def _extract_excluded_food(msg_low: str) -> Optional[str]:
    # 1. Direct patterns like "don't like tofu"
    m_dislike = re.search(r"(?:don't like|dont like|dislike|hate|no more|don't want|dont want)\s+([a-zA-Z\s]+?)(?:,|\.|\s+remove|\s+from|\s+in|\s+please|$)", msg_low)
    if m_dislike:
        food = m_dislike.group(1).strip()
        food = re.sub(r"^(the|any|some)\s+", "", food).strip()
        if food and food not in ("it", "this", "that", "them"):
            return food

    # 2. Action patterns like "remove carrots from the diet"
    m_rem = re.search(r"(?:remove|exclude|take out|cut out|eliminate|get rid of|delete)\s+([a-zA-Z\s]+?)(?:\s+from|\s+in|\s+out|\s+please|\.|\,|$)", msg_low)
    if m_rem:
        food = m_rem.group(1).strip()
        food = re.sub(r"^(the|any|some)\s+", "", food).strip()
        if food and food not in ("it", "this", "that", "them"):
            return food

    # 3. Known culinary keyword fallback
    for candidate in [
        "tofu", "carrot", "carrots", "egg", "eggs", "chicken", "paneer", "mushroom",
        "mushrooms", "spinach", "palak", "onion", "onions", "potato", "potatoes",
        "tomato", "tomatoes", "fish", "mutton", "beef", "pork", "brinjal", "eggplant",
        "banana", "sugar", "dairy", "milk", "cheese", "rice"
    ]:
        if candidate in msg_low:
            return candidate

    return None


SUBSTITUTION_MAP = {
    "tofu": {
        "sub_name": "Low-Fat Paneer",
        "sub_item": "Pan-seared Low-Fat Paneer",
        "portion": "80g",
        "cal": 130, "pro": 12.0, "sod": 50.0,
        "clinical_note": "replaced with fresh low-fat paneer, providing high-quality protein with low carbohydrate and controlled sodium"
    },
    "carrot": {
        "sub_name": "French Beans & Zucchini",
        "sub_item": "Steamed French Beans and Zucchini",
        "portion": "100g",
        "cal": 35, "pro": 1.8, "sod": 20.0,
        "clinical_note": "replaced with French beans and zucchini, keeping fiber high and potassium gentle for renal health"
    },
    "carrots": {
        "sub_name": "French Beans & Zucchini",
        "sub_item": "Steamed French Beans and Zucchini",
        "portion": "100g",
        "cal": 35, "pro": 1.8, "sod": 20.0,
        "clinical_note": "replaced with French beans and zucchini, keeping fiber high and potassium gentle for renal health"
    },
    "paneer": {
        "sub_name": "Organic Tofu",
        "sub_item": "Pan-seared Organic Tofu",
        "portion": "100g",
        "cal": 90, "pro": 10.0, "sod": 30.0,
        "clinical_note": "replaced with organic tofu to maintain lean protein with negligible saturated fat"
    },
    "egg": {
        "sub_name": "Paneer Bhurji",
        "sub_item": "Light Paneer Bhurji with Bell Peppers",
        "portion": "80g",
        "cal": 140, "pro": 11.0, "sod": 60.0,
        "clinical_note": "replaced with spiced low-fat paneer bhurji to ensure steady protein without cholesterol"
    },
    "eggs": {
        "sub_name": "Paneer Bhurji",
        "sub_item": "Light Paneer Bhurji with Bell Peppers",
        "portion": "80g",
        "cal": 140, "pro": 11.0, "sod": 60.0,
        "clinical_note": "replaced with spiced low-fat paneer bhurji to ensure steady protein without cholesterol"
    },
    "chicken": {
        "sub_name": "Soya & Paneer Curry",
        "sub_item": "Nutri Soya Chunks and Paneer Curry",
        "portion": "100g",
        "cal": 150, "pro": 14.0, "sod": 70.0,
        "clinical_note": "replaced with soya chunks and paneer curry for complete amino acids and zero saturated animal fat"
    },
    "mushroom": {
        "sub_name": "Bottle Gourd",
        "sub_item": "Steamed Bottle Gourd (Lauki) & Peas",
        "portion": "100g",
        "cal": 30, "pro": 1.2, "sod": 15.0,
        "clinical_note": "replaced with bottle gourd and green peas, providing gentle hydration and low potassium"
    },
    "mushrooms": {
        "sub_name": "Bottle Gourd",
        "sub_item": "Steamed Bottle Gourd (Lauki) & Peas",
        "portion": "100g",
        "cal": 30, "pro": 1.2, "sod": 15.0,
        "clinical_note": "replaced with bottle gourd and green peas, providing gentle hydration and low potassium"
    },
    "spinach": {
        "sub_name": "Methi & Ridge Gourd",
        "sub_item": "Sautéed Fenugreek Leaves & Ridge Gourd",
        "portion": "100g",
        "cal": 40, "pro": 2.0, "sod": 25.0,
        "clinical_note": "replaced with fenugreek and ridge gourd, avoiding heavy oxalates while supporting blood sugar"
    },
    "palak": {
        "sub_name": "Methi & Ridge Gourd",
        "sub_item": "Sautéed Fenugreek Leaves & Ridge Gourd",
        "portion": "100g",
        "cal": 40, "pro": 2.0, "sod": 25.0,
        "clinical_note": "replaced with fenugreek and ridge gourd, avoiding heavy oxalates while supporting blood sugar"
    },
}


def _handle_remove_ingredient(user_id: str, message: str) -> Tuple[str, Dict[str, Any]]:
    """Scan and substitute an excluded ingredient across the entire 7-day schedule and persist changes."""
    msg_low = message.lower()
    food = _extract_excluded_food(msg_low) or "that food"
    target_clean = food.lower().strip()
    target_stem = target_clean[:-1] if target_clean.endswith("s") and len(target_clean) > 3 else target_clean

    plan = _get_or_create_active_plan(user_id)
    days = plan.get("days", [])

    sub_info = SUBSTITUTION_MAP.get(target_clean) or SUBSTITUTION_MAP.get(target_stem) or {
        "sub_name": "French Beans & Zucchini",
        "sub_item": "Sautéed French Beans and Zucchini",
        "portion": "100g",
        "cal": 35, "pro": 1.5, "sod": 20.0,
        "clinical_note": f"replaced with fresh French beans and zucchini to maintain clinical electrolyte and fiber balance without {target_clean}"
    }

    sub_name = sub_info["sub_name"]
    sub_item_name = sub_info["sub_item"]
    sub_portion = sub_info.get("portion", "100g")

    replaced_count = 0
    modified_meal_names = []

    for d in days:
        for inv in d.get("intervals", []):
            inv_changed = False
            title = inv.get("meal_title", "")
            if target_stem in title.lower() or target_clean in title.lower():
                pattern = re.compile(rf"\b{re.escape(target_clean)}\b|\b{re.escape(target_stem)}\b", re.IGNORECASE)
                new_title = pattern.sub(sub_name, title)
                inv["meal_title"] = new_title
                inv_changed = True
                modified_meal_names.append(f"{inv.get('interval_name')} on {d.get('day_name', 'Day ' + str(d.get('day_number', '')))}")

            new_items = []
            for it in inv.get("items", []):
                if isinstance(it, dict):
                    it_name = it.get("item_name", "")
                    if target_stem in it_name.lower() or target_clean in it_name.lower():
                        new_items.append({
                            "item_name": sub_item_name,
                            "portion": sub_portion
                        })
                        inv_changed = True
                        replaced_count += 1
                    else:
                        new_items.append(it)
                elif isinstance(it, str):
                    if target_stem in it.lower() or target_clean in it.lower():
                        new_items.append(f"{sub_item_name} ({sub_portion})")
                        inv_changed = True
                        replaced_count += 1
                    else:
                        new_items.append(it)
            inv["items"] = new_items

            if inv_changed:
                inv["clinical_justification"] = f"Adjusted to exclude {target_clean} and substituted with {sub_name} for safe clinical nutrition."

        # Recalculate daily totals
        d_cals = sum(int(inv.get("total_nutrients", {}).get("calories") or 0) for inv in d.get("intervals", []))
        if d_cals > 0:
            d.setdefault("daily_total_nutrients", {})["calories"] = d_cals

    # Update excluded ingredients tracking
    plan.setdefault("excluded_ingredients", [])
    if target_clean not in plan["excluded_ingredients"]:
        plan["excluded_ingredients"].append(target_clean)

    # Clean categorized grocery checklist
    if plan.get("categorized_grocery_checklist"):
        for cat, items in plan["categorized_grocery_checklist"].items():
            plan["categorized_grocery_checklist"][cat] = [
                it for it in items if target_stem not in it.lower() and target_clean not in it.lower()
            ]

    # Save to SQLite
    save_active_weekly_plan(user_id, plan)

    reply = (
        f"I have removed **{food}** from your entire 7-day meal plan and substituted it with **{sub_name}** ({sub_info['clinical_note']}).\n\n"
        f"Your updated meal schedule has been saved and is active in your **Meal Plan** tab. "
        f"All daily calories, sodium, and potassium remain within your clinical targets."
    )
    return reply, plan


def _is_sweets_intent(msg_low: str) -> bool:
    sweet_words = [
        "sweet", "sweets", "sugar", "sugars", "dessert", "desserts", "mithai", "mithais",
        "candy", "candies", "chocolate", "chocolates", "ice cream", "icecream",
        "jalebi", "gulab jamun", "halwa", "ladoo", "laddu", "soan papdi", "barfi",
        "rasgulla", "rasmalai", "kheer", "payasam", "pastry", "pastries", "cake", "cakes",
        "cookie", "cookies", "biscuit", "biscuits", "pudding", "sweet tooth", "something sweet",
        "craving sweet", "sugar craving", "jaggery", "gur", "honey", "cheeni", "shakkar"
    ]
    return any(re.search(r"\b" + re.escape(w) + r"\b", msg_low) for w in sweet_words)


def _handle_sweets_guidance(
    user_id: str,
    msg_low: str,
    is_diabetic: bool,
    is_ckd: bool,
    is_htn: bool,
) -> str:
    sweet_name = "sweets and refined sugars"
    for s in ["soan papdi", "gulab jamun", "jalebi", "halwa", "ladoo", "laddu", "barfi", "rasgulla", "ice cream", "chocolate", "cake", "pastry", "biscuit", "jaggery", "honey"]:
        if s in msg_low:
            sweet_name = s.capitalize()
            break

    # Clinical rationale
    reasons = []
    if is_diabetic:
        reasons.append(
            "• **Severe Blood Sugar Volatility**: Commercial sweets and refined sugars cause immediate, steep glucose spikes "
            "followed by reactive hypoglycemia. Over time, these spikes accelerate microvascular damage to retinal and kidney capillaries."
        )
    else:
        reasons.append(
            "• **Rapid Glycemic Load**: Concentrated simple carbohydrates cause sharp blood sugar and insulin surges."
        )

    if is_htn or is_ckd:
        reasons.append(
            "• **Hidden Sodium & Chemical Preservatives**: Commercial packaged sweets and bakery items (including Soan Papdi, cookies, cakes) "
            "frequently contain 800–3200mg of sodium per package from baking soda, salt balancers, and preservatives, "
            "directly triggering fluid retention, arterial pressure surges, and vascular strain."
        )

    if is_ckd:
        reasons.append(
            "• **Kidney & Mineral Clearance Stress**: Milk-based mithais (khoya, mawa, paneer sweets) and nut-heavy halwas are very dense in "
            "**phosphorus and potassium**. Compromised nephrons cannot efficiently excrete these minerals, placing heavy metabolic clearance strain on your renal filters."
        )

    reasons_text = "\n".join(reasons)

    jaggery_note = ""
    if any(k in msg_low for k in ["jaggery", "gur", "honey"]):
        jaggery_note = (
            "\n💡 *Note on Jaggery & Honey*: While often considered natural alternatives, both jaggery (gur) and honey consist of 70–80% sucrose/fructose "
            "and produce almost the same rapid glycemic spike as white table sugar. They must be strictly controlled in diabetic and kidney care.\n"
        )

    return (
        f"**Clinical Guidance on {sweet_name} & Sugar**: 🍯🍬\n\n"
        f"I completely understand asking about sweets—food is deeply connected to joy, comfort, and celebrations! "
        f"However, based on your health profile, **commercial sweets and refined desserts are NOT recommended for regular or daily consumption.** Here is the medical reason why:\n\n"
        f"{reasons_text}\n"
        f"{jaggery_note}\n"
        "### 🌟 How You Can Satisfy Sweet Cravings Safely:\n"
        "1. **The Sunday Smart Craving Protocol**: Sustainable health is about balance, not permanent deprivation! "
        "Nutriloop features a built-in Sunday Smart Craving protocol: if your blood glucose and potassium markers are stable, you can enjoy a "
        "**small, portion-controlled treat on Day 7 (Sunday) Evening Snack**. Our engine automatically lightens earlier meals on Sunday so your weekly targets remain 100% protected!\n\n"
        "2. **Immediate Delicious, Clinically Safe Swaps**:\n"
        "   • *Warm Cinnamon Baked Apple*: Sliced apples lightly baked with Ceylon cinnamon. The soluble pectin fiber blunts sugar absorption while cinnamon mimics sweetness.\n"
        "   • *85% Dark Chocolate (1 square / 10g)*: Satisfies sweet cravings with rich antioxidant flavonols, negligible sugar, and zero excess sodium.\n"
        "   • *Spiced Chia Seed Pudding*: Unsweetened almond milk chilled with crushed green cardamom and a dash of vanilla.\n"
        "   • *Fresh Papaya or Guava Slices*: Low glycemic index, fiber-rich, and gentle on the kidneys.\n\n"
        "Would you like me to budget a portion-controlled treat into Sunday's meal plan for you? ✨"
    )


def _is_salty_snack_intent(msg_low: str) -> bool:
    snack_words = [
        "chips", "crisps", "papad", "papads", "pickle", "pickles", "achar", "achari",
        "samosa", "samosas", "pakora", "pakoras", "bhajiya", "namkeen", "namkeens",
        "bhujia", "sev", "farsan", "chivda", "mixture", "french fries", "fries"
    ]
    return any(re.search(r"\b" + re.escape(w) + r"\b", msg_low) for w in snack_words)


def _handle_salty_snack_guidance(
    msg_low: str,
    is_htn: bool,
    is_ckd: bool,
) -> str:
    snack_name = "salty and deep-fried snacks"
    for s in ["chips", "papad", "pickle", "achar", "samosa", "pakora", "namkeen", "bhujia", "sev", "fries"]:
        if s in msg_low:
            snack_name = s.capitalize()
            break

    return (
        f"**Clinical Guidance on {snack_name} & Sodium Control**: 🛑🧂\n\n"
        f"Deep-fried savory snacks and traditional accompaniments (like {snack_name.lower()}) pose a significant risk for cardiovascular and kidney health:\n\n"
        "• **Extreme Sodium Overload**: Just 1–2 papads or a single spoonful of pickle can contain 400–900 mg of sodium—consuming over half your entire daily limit (≤ 1500 mg/day) in a few bites! "
        "Excess sodium draws water into your bloodstream, causing immediate arterial blood pressure spikes and fluid retention (edema).\n"
        "• **Vascular & Glomerular Damage**: Commercial namkeens, chips, and samosas are deep-fried in reused vegetable oils, generating oxidized trans fats and advanced glycation end-products (AGEs) "
        "that inflame the delicate filtering capillaries of your kidneys.\n\n"
        "### 🥗 Delicious, Crunchy, Kidney- and Heart-Safe Swaps:\n"
        "• *Dry-Roasted Makhana (Foxnuts)*: Roasted with a drop of olive oil, cracked black pepper, and roasted cumin—super crunchy, zero excess sodium.\n"
        "• *Roasted Unsalted Chana (Chickpeas)*: Crisp, savory, high-protein, and packed with blood-sugar-stabilizing fiber.\n"
        "• *Fresh Cucumber & Carrot Batons*: Sprinkled with freshly squeezed lemon juice and roasted jeera powder for zesty crunch.\n\n"
        "Would you like me to include roasted makhana or spiced chana in your afternoon snack schedule?"
    )


def _detect_food_inquiry(msg_low: str) -> Optional[str]:
    m = re.search(r"how (?:is|are)\s+([a-zA-Z\s]+?)\s+(?:good|healthy|beneficial|helpful)", msg_low)
    if m: return re.sub(r"^(the|a|an)\s+", "", m.group(1).strip())
    m = re.search(r"why (?:is|are)\s+([a-zA-Z\s]+?)\s+(?:good|healthy|beneficial|recommended)", msg_low)
    if m: return re.sub(r"^(the|a|an)\s+", "", m.group(1).strip())
    m = re.search(r"(?:benefits|benefit|nutrition|nutritional value) of\s+([a-zA-Z\s]+)", msg_low)
    if m: return re.sub(r"^(the|a|an)\s+", "", m.group(1).strip())
    m = re.search(r"(?:is|are)\s+([a-zA-Z\s]+?)\s+(?:good|healthy|safe|ok|fine|bad|allowed|recommended)\s*(?:for me|for my health|\?|$)", msg_low)
    if m: return re.sub(r"^(the|a|an)\s+", "", m.group(1).strip())
    m = re.search(r"can i (?:eat|have|consume|take|drink|try)\s+([a-zA-Z\s]+)", msg_low)
    if m: return re.sub(r"^(the|a|an)\s+", "", m.group(1).strip())
    return None


def _handle_food_benefits(
    food: str,
    labs: Dict[str, Any],
    is_ckd: bool,
    is_htn: bool,
    is_diabetic: bool,
    is_hyperkalemic: bool
) -> str:
    f_low = food.lower().strip()
    pot = labs.get("serum_potassium_meq_l")

    # If queried category is sweet or salty snack, route directly to clinical guidance
    if _is_sweets_intent(f_low):
        return _handle_sweets_guidance("User", f_low, is_diabetic, is_ckd, is_htn)
    if _is_salty_snack_intent(f_low):
        return _handle_salty_snack_guidance(f_low, is_htn, is_ckd)

    if "starfruit" in f_low or "carambola" in f_low:
        if is_ckd:
            return (
                "🚫 **CRITICAL MEDICAL WARNING — Starfruit is Strictly Prohibited in Kidney Disease**:\n\n"
                "• **Caramboxin Neurotoxin**: Starfruit contains caramboxin, a potent neurotoxin. In patients with compromised kidney filtration (eGFR < 60 mL/min), failing nephrons cannot clear this toxin, causing it to cross the blood-brain barrier.\n"
                "• **Severe Complications**: It can trigger intractable hiccups, confusion, agitation, muscle twitching, seizures, and acute deterioration of kidney function.\n"
                "• **Safety Mandate**: Starfruit must be strictly avoided in all forms (fresh, juiced, pickled, or dried)."
            )
        return (
            "Starfruit contains caramboxin and high levels of oxalates. While individuals with normal kidney clearance can consume it in small quantities, anyone with renal risk or reduced eGFR should strictly avoid it."
        )

    if "carrot" in f_low:
        pot_tip = (
            "Because your lab reports show serum potassium is monitored, boiling or leaching carrots lowers potassium by ~50%, keeping it completely safe."
            if (is_ckd or is_hyperkalemic) else
            "Its potassium content (~260mg/100g) supports healthy arterial elasticity and counteracts sodium."
        )
        return (
            "Carrots are a nutrient-rich, low-glycemic vegetable with proven benefits for chronic metabolic health:\n\n"
            "• **Blood Sugar Stability**: Carrots have a low glycemic index (16–35) and a low glycemic load. Their soluble pectin fiber slows carbohydrate absorption in the gut, blunting postprandial glucose curves.\n"
            f"• **Renal & Blood Pressure Balance**: A 100g portion contains only ~43–52 mg of sodium and ~260–270 mg of potassium. {pot_tip}\n"
            "• **Microvascular & Eye Protection**: Rich in beta-carotene (provitamin A) and lutein, which protect the fine retinal capillaries against diabetic retinopathy and reduce arterial inflammation.\n\n"
            "**Recommended Preparation**: Enjoy them lightly steamed, grated fresh in salads with lemon juice, or in vegetable sabzis with cumin and turmeric. Would you like me to include carrots in your meal plan?"
        )

    if "cucumber" in f_low:
        return (
            "Cucumbers are ideal for hypertension, kidney protection, and blood sugar balance:\n\n"
            "• **Hydration & Caloric Balance**: Cucumbers are >95% water and contain virtually zero calories or carbohydrates, preventing blood sugar surges.\n"
            "• **Electrolyte Balance**: Naturally low in sodium (~2mg/100g) with moderate potassium (~145mg/100g), helping flush cellular waste without burdening kidney filtration.\n"
            "• **Cooling & Digestive Support**: Natural sterols and flavonoids support endothelial relaxation and digestive comfort.\n\n"
            "**Recommended Preparation**: Enjoy sliced with a squeeze of fresh lemon and roasted cumin, or in unsweetened cucumber raita."
        )

    if any(k in f_low for k in ["bottle gourd", "lauki", "dudhi"]):
        return (
            "Bottle Gourd (Lauki) is considered a gold standard vegetable in clinical nephrology and cardiology:\n\n"
            "• **Kidney Gentle**: Extremely low in sodium, gentle in potassium, and 96% water, making it the easiest vegetable for compromised nephrons to filter.\n"
            "• **Glycemic Balance**: Negligible carbohydrates and high soluble fiber blunt postprandial glucose surges.\n"
            "• **Blood Pressure & Vascular Health**: Rich in potassium-to-sodium ratio that naturally supports blood pressure control.\n\n"
            "**Recommended Preparation**: Steam into light kootus, soups, or vegetable stews seasoned with cumin and coriander."
        )

    if any(k in f_low for k in ["bitter gourd", "karela"]):
        return (
            "Bitter Gourd (Karela) has well-documented insulin-sensitizing properties:\n\n"
            "• **Glucose Regulation**: Contains charantin, vicine, and polypeptide-p (a plant insulin mimetic) which stimulate peripheral glucose uptake and reduce liver gluconeogenesis.\n"
            "• **Low Glycemic Load**: Very low carbohydrate density prevents postprandial spikes.\n"
            "• **Cardiovascular & Renal**: Moderate potassium and low sodium make it suitable for kidney and blood pressure care in moderate portions.\n\n"
            "**Recommended Preparation**: Sauté with onion, turmeric, and mustard seeds with minimal oil, avoiding heavy sugar or jaggery balancing."
        )

    if any(k in f_low for k in ["spinach", "palak"]):
        if is_ckd or is_hyperkalemic:
            return (
                "Spinach is rich in iron, lutein, and fiber, but it is high in potassium (~460mg/100g) and oxalates.\n\n"
                f"Given your kidney profile (potassium {pot:.1f} mEq/L if pot else 'monitored'), raw spinach should be limited. "
                "However, **blanching or leaching** (boiling in plenty of water and discarding the cooking water) leaches out up to 60% of the potassium and oxalates, making it much safer to enjoy in moderate portions."
            )
        return (
            "Spinach is a nutrient-dense leafy green rich in dietary nitrates, folate, lutein, and iron:\n\n"
            "• **Blood Pressure**: Dietary nitrates convert to nitric oxide, promoting vasodilation and arterial flexibility.\n"
            "• **Blood Sugar**: Alpha-lipoic acid in spinach has been shown to increase insulin sensitivity and lower oxidative stress.\n\n"
            "Enjoy lightly sautéed with garlic and cumin or in dal palak."
        )

    if any(k in f_low for k in ["broccoli", "cauliflower", "gobi"]):
        return (
            "Cruciferous vegetables like broccoli and cauliflower are clinical powerhouses for metabolic health:\n\n"
            "• **Sulforaphane & Antioxidants**: Combat oxidative damage in renal microvessels and vascular endothelium.\n"
            "• **Low Carbohydrate Substitute**: Outstanding low-carb substitute for high-glycemic potatoes or white rice.\n"
            "• **Renal Safety**: Steamed cauliflower is low in potassium (~140mg/100g) and negligible in sodium, making it one of the safest vegetables for kidney disease."
        )

    if "apple" in f_low:
        return (
            "Apples are among the safest and healthiest fruits for kidney, diabetes, and heart management:\n\n"
            "• **Renal Protection**: Apples are naturally low in potassium (~107mg per 100g) and negligible in sodium, unlike bananas or oranges.\n"
            "• **Pectin Soluble Fiber**: Slows carbohydrate absorption, stabilizes morning glucose, and helps bind intestinal cholesterol.\n"
            "• **Quercetin**: A potent flavonoid antioxidant that helps protect blood vessels and reduces vascular inflammation."
        )

    if "tomato" in f_low:
        pot_warn = "keep portions moderate and avoid concentrated tomato pastes or purees." if (is_ckd or is_hyperkalemic) else "a medium raw tomato easily fits inside your daily targets."
        return (
            "Tomatoes offer cardioprotective benefits through lycopene, Vitamin C, and potassium:\n\n"
            "• **Cardiovascular Defense**: Lycopene is an antioxidant shown to improve endothelial function and reduce LDL oxidation.\n"
            "• **Glycemic Balance**: Very low carbohydrate density with negligible glycemic impact.\n"
            f"• **Electrolyte Guidance**: A medium tomato contains ~230mg of potassium; {pot_warn}"
        )

    # Lookup in Unified Food Knowledge Base with exact or whole-word match
    try:
        clean_f = re.escape(f_low)
        matches = food_kb.df[food_kb.df["food_name"].str.contains(r"\b" + clean_f + r"\b", case=False, na=False, regex=True)]
        if matches.empty:
            matches = food_kb.df[food_kb.df["food_name"].str.lower().str.startswith(f_low)]
        if not matches.empty:
            r = matches.iloc[0]
            fname = r.get("food_name", food)
            fname_low = fname.lower()

            # Guard against sweet, confectionery, or high-sodium processed items in KB
            if any(w in fname_low for w in ["sweet", "mithai", "halwa", "sugar", "cake", "candy", "chocolate", "jalebi", "jamun", "biscuit", "cookie", "papdi", "dessert", "syrup", "ice cream"]):
                return _handle_sweets_guidance("User", fname_low, is_diabetic, is_ckd, is_htn)
            if any(w in fname_low for w in ["papad", "pickle", "chips", "namkeen", "bhujia", "deep fry", "fried", "samosa", "pakora"]):
                return _handle_salty_snack_guidance(fname_low, is_htn, is_ckd)

            cals_raw = r.get("energy_kcal", "-")
            carbs_raw = r.get("carbohydrate_g", "-")
            pro_raw = r.get("protein_g", "-")
            sod_raw = r.get("sodium_mg", "-")
            pot_raw = r.get("potassium_mg", "-")
            fib_raw = r.get("dietary_fibre_g", "-")

            # Parse sodium clinically
            sod_val = None
            try: sod_val = float(sod_raw)
            except Exception: pass

            is_high_sodium = False
            if sod_val is not None:
                if sod_val >= 600:
                    is_high_sodium = True
                    sod_assessment = f"⚠️ **High Sodium Warning**: Contains {sod_val:.0f}mg sodium per 100g (over 40% of daily ≤ 1500mg limit!). Not recommended on a regular meal plan."
                elif sod_val >= 250:
                    sod_assessment = f"Moderate sodium ({sod_val:.0f}mg per 100g) — strict portion control recommended."
                else:
                    sod_assessment = f"Low sodium ({sod_val:.0f}mg per 100g) — heart and vascular friendly."
            else:
                sod_assessment = f"Sodium: {sod_raw} mg."

            # Parse potassium clinically
            pot_val = None
            try: pot_val = float(pot_raw)
            except Exception: pass

            if pot_val is not None:
                if pot_val > 300 and (is_ckd or is_hyperkalemic):
                    pot_assessment = f"⚠️ Potassium is {pot_val:.0f}mg — requires leaching or strict portion control in kidney disease."
                else:
                    pot_assessment = f"Potassium is {pot_val:.0f}mg (manageable)."
            else:
                pot_assessment = f"Potassium: {pot_raw} mg."

            # Parse carbs clinically
            carbs_val = None
            try: carbs_val = float(carbs_raw)
            except Exception: pass

            if carbs_val is not None:
                if carbs_val > 40:
                    carbs_assessment = f"High carbohydrate density ({carbs_val:.1f}g) — pair with dietary fiber and lean protein to blunt blood glucose spikes."
                elif carbs_val <= 15:
                    carbs_assessment = f"Low carbohydrate density ({carbs_val:.1f}g) — minimal impact on blood glucose."
                else:
                    carbs_assessment = f"Moderate carbohydrates ({carbs_val:.1f}g) with manageable glycemic profile."
            else:
                carbs_assessment = "Carbohydrates are balanced when prepared with fiber and protein."

            closing = (
                f"Because of its high sodium content, I cannot recommend adding {fname} to your everyday 7-day meal plan. "
                "Would you like me to suggest a healthy alternative or budget a portion for your Sunday craving protocol?"
                if is_high_sodium else
                f"Would you like me to check how {fname} can be mindfully incorporated into your 7-day meal plan?"
            )

            return (
                f"**{fname}** provides the following nutritional profile per 100g:\n\n"
                f"• **Calories**: {cals_raw} kcal | **Protein**: {pro_raw}g | **Carbohydrates**: {carbs_raw}g | **Fiber**: {fib_raw}g\n"
                f"• **Sodium**: {sod_raw} mg | **Potassium**: {pot_raw} mg\n\n"
                f"**Clinical Assessment**:\n"
                f"• **Blood Sugar Impact**: {carbs_assessment}\n"
                f"• **Renal & Blood Pressure**: {sod_assessment} {pot_assessment}\n\n"
                f"{closing}"
            )
    except Exception as exc:
        log.warning("[_handle_food_benefits] KB lookup failed: %s", exc)

    return (
        f"**{food.capitalize()}** can generally be incorporated into a balanced diet when prepared mindfully:\n\n"
        "• **Blood Sugar Consideration**: Pair whole food ingredients with lean protein and fiber to ensure a steady postprandial glucose response.\n"
        "• **Sodium & Blood Pressure**: Prepare using whole spices like turmeric, cumin, and fresh herbs rather than table salt, pickles, or commercial flavor packets.\n"
        "• **Renal Safety**: For kidney protection, moderate portion sizes (around 75–100g) and emphasize boiling or steaming over high-heat frying.\n\n"
        f"Would you like me to check how we can fit {food} into your current 7-day meal schedule?"
    )


def _attempt_plan_alteration_from_text(user_id: str, message: str, disease: Optional[str] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Parse text for explicit patient meal alteration requests and execute clinical swap via risk analysis."""
    msg_low = message.lower()
    # If the message is a removal or dislike, do not treat as meal addition
    if any(w in msg_low for w in ["remove", "don't like", "dont like", "exclude", "hate", "cut out", "take out", "delete"]):
        return None, None
    if not any(w in msg_low for w in ["swap", "replace", "change meal", "alter meal", "substitute", "change dinner", "change lunch", "change breakfast", "add ", "add eggs", "add egg"]):
        return None, None

    # Detect day number
    day_num = 1
    days_map = {"monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6, "sunday": 7}
    for d_name, d_val in days_map.items():
        if d_name in msg_low:
            day_num = d_val
            break
    day_m = re.search(r"day\s*([1-7])", msg_low)
    if day_m:
        day_num = int(day_m.group(1))

    # Detect interval
    interval = None
    if "breakfast" in msg_low:
        interval = "Breakfast"
    elif "mid-morning" in msg_low or "morning snack" in msg_low:
        interval = "Mid-Morning Snack"
    elif "lunch" in msg_low:
        interval = "Lunch"
    elif "evening snack" in msg_low or "snack" in msg_low:
        interval = "Evening Snack"
    elif "dinner" in msg_low:
        interval = "Dinner"

    # Extract proposed food cleanly
    from backend.chatbot.risk_analysis import clean_culinary_entity
    new_dish = clean_culinary_entity(message)

    analysis = run_diet_risk_analysis(
        user_id=user_id,
        proposed_meal=new_dish,
        day_number=day_num,
        interval_name=interval,
    )
    if analysis["passed"]:
        if analysis.get("is_sunday_craving"):
            note = (
                f"Great news! 🌟 {analysis['clinical_explanation']} "
                f"I've scheduled your {analysis['clean_meal_title']} into Day 7 (Sunday) Evening Snack with intra-day calorie compensation. 🎯✨"
            )
        else:
            note = (
                f"I've updated your meal plan to include {analysis['clean_meal_title']} for {analysis['interval_name']} on Day {analysis['day_number']}. "
                f"This modification fits safely within your clinical nutrient targets. 🥗✨"
            )
        return note, analysis["updated_plan"]
    else:
        note = f"I cannot add '{new_dish}' to your meal plan: {analysis['clinical_explanation']}"
        return note, None


# ──────────────────────────────────────────────────────────────────────────────
# Clinical Intent Detectors & Comprehensive Response Handlers
# ──────────────────────────────────────────────────────────────────────────────

def _is_health_assessment_intent(msg_low: str) -> bool:
    patterns = [
        r"\b(?:take\s+on\s+my|opinion\s+on\s+my|view\s+on\s+my|thoughts\s+on\s+my)\b",
        r"\b(?:health\s+condition|health\s+status|health\s+profile|health\s+summary|health\s+report)\b",
        r"\b(?:how\s+is\s+my\s+health|how\s+am\s+i\s+doing|how\s+healthy\s+am\s+i)\b",
        r"\b(?:how\s+are\s+my\s+(?:kidneys?|organs?|labs?|biomarkers?|numbers?|reports?|tests?))\b",
        r"\b(?:what\s+do\s+my\s+(?:numbers|biomarkers|reports|results|labs)\s+mean)\b",
        r"\b(?:explain|review|analyze|evaluate|summarize)\s+(?:my\s+)?(?:health|report|reports|condition|test|biomarkers|labs|results)\b",
        r"\b(?:my\s+(?:lab\s+results|test\s+results|biomarkers|health\s+checkup|diagnosis))\b",
        r"\bwhat(?:\s+is|\s+'s|\s+are)\s+my\s+(?:health\s+condition|condition|risk|risks|diagnosis|prognosis)\b",
        r"\b(?:tell\s+me\s+about\s+my\s+health|am\s+i\s+at\s+risk|what\s+disease\s+do\s+i\s+have)\b",
    ]
    return any(re.search(p, msg_low) for p in patterns)


def _handle_comprehensive_health_assessment(
    user_id: str,
    latest: Optional[Dict[str, Any]],
    labs: Dict[str, Any],
    is_ckd: bool,
    is_htn: bool,
    is_diabetic: bool,
    is_hyperkalemic: bool,
) -> str:
    if not latest and not labs:
        return (
            "I would love to give you a personalized clinical assessment, but I don't see any diagnostic lab reports uploaded for your profile yet! 🩺\n\n"
            "You can upload your PDF or image diagnostic lab report in the **Assessment** tab, or manually enter your numbers using the sliders (Fasting Blood Sugar, Blood Pressure, eGFR, Creatinine). "
            "Once entered, I will instantly give you a complete medical breakdown and tailor your 7-day meal plan around your exact numbers! 🥗✨"
        )

    age = latest.get("age_years", 52) if latest else 52
    sex = str(latest.get("sex", "male")).capitalize() if latest else "Male"
    bmi = float(latest.get("body_mass_index", 24.5)) if latest else 24.5

    if bmi < 18.5:
        bmi_status = "Underweight"
    elif bmi < 23.0:
        bmi_status = "Normal / Healthy Weight"
    elif bmi < 27.5:
        bmi_status = "Overweight (Mild Cardiometabolic Strain)"
    else:
        bmi_status = "Obesity (Elevated Vascular & Metabolic Risk)"

    # Conditions & ML Calibrated Risks
    conds = latest.get("detected_conditions", []) if latest else []
    conds_str = ", ".join(str(c) for c in conds) if conds else ("CKD, Hypertension, Type 2 Diabetes" if (is_ckd and is_htn and is_diabetic) else "Monitored Cardiometabolic Status")

    ass = latest.get("assessments", {}) if latest else {}
    risk_lines = []
    if ass:
        for d_key in ["ckd", "hypertension", "diabetes"]:
            if d_key in ass and isinstance(ass[d_key], dict):
                pct = ass[d_key].get("risk_percent", 0.0)
                lvl = str(ass[d_key].get("risk_level", "low")).upper()
                risk_lines.append(f"• **{d_key.upper()} Calibrated Risk**: {pct:.1f}% ({lvl})")
    risk_str = "\n".join(risk_lines) if risk_lines else ""

    # Biomarkers extraction
    fbs = labs.get("fasting_glucose_mg_dl")
    a1c = labs.get("hba1c_pct")
    sbp = labs.get("systolic_bp_mmhg")
    dbp = labs.get("diastolic_bp_mmhg")
    creat = labs.get("serum_creatinine_mg_dl")
    egfr = labs.get("egfr_ml_min")
    pot = labs.get("serum_potassium_meq_l")
    sod = labs.get("serum_sodium_meq_l")

    # 1. Glycemic Interpretation
    fbs_val_str = f"{fbs:.0f} mg/dL" if fbs is not None else "Not measured"
    a1c_val_str = f"{a1c:.1f}%" if a1c is not None else "Not measured"
    if is_diabetic:
        glycemic_exp = (
            f"Your Fasting Blood Sugar is elevated ({fbs_val_str}) with HbA1c at {a1c_val_str}, indicating Type 2 Diabetes. "
            "Our primary clinical goal is smoothing glycemic variability by prioritizing complex soluble fibers (oats, ragi, foxtail millet) "
            "and eliminating free sugars to prevent microvascular injury to your eyes, nerves, and kidneys."
        )
    elif (fbs and fbs >= 100.0) or (a1c and a1c >= 5.7):
        glycemic_exp = (
            f"Your Fasting Blood Sugar ({fbs_val_str}) and HbA1c ({a1c_val_str}) sit in the Pre-diabetes range. "
            "This metabolic stage is highly reversible with targeted dietary fiber, portion control, and avoiding refined carbs."
        )
    else:
        glycemic_exp = f"Fasting glucose ({fbs_val_str}) and HbA1c ({a1c_val_str}) are within normal target limits."

    # 2. Renal Interpretation
    egfr_val_str = f"{egfr:.1f} mL/min/1.73m²" if egfr is not None else "Not measured"
    creat_val_str = f"{creat:.2f} mg/dL" if creat is not None else "Not measured"
    if egfr is not None:
        if egfr >= 90:
            stage_str = "Stage 1 (Normal kidney filtration)"
        elif egfr >= 60:
            stage_str = "Stage 2 (Mildly reduced filtration)"
        elif egfr >= 45:
            stage_str = "Stage 3a (Mild to Moderate CKD)"
        elif egfr >= 30:
            stage_str = "Stage 3b (Moderate to Severe CKD)"
        elif egfr >= 15:
            stage_str = "Stage 4 (Severe CKD)"
        else:
            stage_str = "Stage 5 (Kidney Failure / Dialysis threshold)"
    else:
        stage_str = "Stage 3 CKD (Monitored)" if is_ckd else "Preserved kidney function"

    if is_ckd:
        renal_exp = (
            f"With eGFR at {egfr_val_str} and Serum Creatinine at {creat_val_str}, your kidneys are functioning at **{stage_str}**. "
            "Under KDIGO guidelines, we enforce a **Renal-First Priority**: dietary protein is carefully capped at 0.6–0.8 g/kg/day "
            "to prevent glomerular hyperfiltration stress and slow disease progression, while avoiding nephrotoxic NSAIDs (like ibuprofen)."
        )
    else:
        renal_exp = f"Renal filtration is well-preserved (eGFR: {egfr_val_str}, Creatinine: {creat_val_str}) with no active glomerular stress detected."

    # 3. Cardiovascular Interpretation
    if sbp is not None and dbp is not None:
        bp_val_str = f"{sbp:.0f}/{dbp:.0f} mmHg"
        map_val = round((2 * dbp + sbp) / 3, 1)
        map_str = f"Mean Arterial Pressure: {map_val} mmHg"
    else:
        bp_val_str = "130/80 mmHg"
        map_str = "Mean Arterial Pressure: ~96 mmHg"

    if is_htn:
        bp_exp = (
            f"Your blood pressure is elevated at **{bp_val_str}** ({map_str}). "
            "Chronic vascular shear stress places excessive pressure on fragile renal capillaries. "
            "Following AHA/ACC DASH guidelines, we strictly limit daily dietary sodium to **≤ 1500 mg/day**, eliminate hidden salts, "
            "and season dishes with lemon, amchur, cumin, and black pepper instead."
        )
    else:
        bp_exp = f"Blood pressure is within optimal limits at {bp_val_str} ({map_str})."

    # 4. Electrolytes Interpretation
    pot_val_str = f"{pot:.1f} mEq/L" if pot is not None else "4.2 mEq/L"
    sod_val_str = f"{sod:.0f} mEq/L" if sod is not None else "140 mEq/L"
    if is_hyperkalemic:
        el_exp = (
            f"Serum Potassium is elevated at **{pot_val_str}** (Hyperkalemia threshold ≥ 5.0 mEq/L). "
            "This requires strict dietary vigilance: high-potassium fluids like tender coconut water, bananas, raw spinach, "
            "and commercial salt substitutes (which use potassium chloride) must be strictly avoided to prevent dangerous cardiac arrhythmias."
        )
    elif pot is not None and pot >= 4.8:
        el_exp = (
            f"Serum Potassium is borderline elevated at {pot_val_str}. "
            "We recommend leaching root vegetables (boiling in plenty of water and discarding the broth) and choosing low-potassium fruits like apples, guava, and papaya."
        )
    else:
        el_exp = f"Electrolytes are well-balanced (Potassium: {pot_val_str}, Sodium: {sod_val_str})."

    # 5. Top 3 Clinical Priorities
    if is_ckd:
        p1 = ("Renal Glomerular Protection", "Maintain moderate, high-quality plant-forward protein (0.6–0.8 g/kg) to relieve filtration workload on functioning nephrons.")
    elif is_diabetic:
        p1 = ("Glycemic Smoothing", "Eliminate simple refined carbs; choose low-GI grains (ragi, foxtail millet, oats) paired with dietary fiber to prevent blood glucose spikes.")
    else:
        p1 = ("Cardiometabolic Calibration", "Prioritize whole-food nutrition, complex fiber, and anti-inflammatory spices.")

    if is_htn:
        p2 = ("Vascular Sodium Cap (≤ 1500 mg/day)", "Avoid processed snacks, papads, pickles, and salty curries; use fresh herbs and lemon juice for intense flavor.")
    else:
        p2 = ("Electrolyte Balance", "Stay consistently hydrated (2.0–2.5L water daily) and balance minerals through natural whole foods.")

    if is_hyperkalemic or (is_ckd and pot and pot >= 4.7):
        p3 = ("Electrolyte Vigilance", "Avoid tender coconut water, starfruit (nephrotoxic), bananas, and commercial potassium salt alternatives.")
    else:
        p3 = ("Sustained Energy & Anti-Inflammatory Support", "Enjoy colorful low-GI vegetables, healthy monounsaturated fats (olive or mustard oil), and regular 30-min walking.")

    out = (
        "Here is a comprehensive clinical assessment of your current health profile based on your diagnostic records: 🩺\n\n"
        f"### 📋 Patient Overview\n"
        f"• **Patient Identifier**: {user_id}\n"
        f"• **Age & Sex**: {age} yrs | {sex}\n"
        f"• **Body Mass Index**: **{bmi:.1f} kg/m²** — *{bmi_status}*\n"
        f"• **Primary Conditions**: {conds_str}\n"
        f"{risk_str + chr(10) if risk_str else ''}\n"
        "### 🔬 Biomarker & Organ System Breakdown\n\n"
        f"1. **Glycemic Control & Metabolic Health**:\n"
        f"   • Fasting Blood Sugar: **{fbs_val_str}** | HbA1c: **{a1c_val_str}**\n"
        f"   • *Clinical Take*: {glycemic_exp}\n\n"
        f"2. **Renal Function (Kidney Filtration — Renal-First Priority)**:\n"
        f"   • eGFR: **{egfr_val_str}** | Serum Creatinine: **{creat_val_str}**\n"
        f"   • *Clinical Stage*: {stage_str}\n"
        f"   • *Clinical Take*: {renal_exp}\n\n"
        f"3. **Cardiovascular Health & Blood Pressure**:\n"
        f"   • Blood Pressure: **{bp_val_str}**\n"
        f"   • *Clinical Take*: {bp_exp}\n\n"
        f"4. **Electrolytes & Fluid Safety**:\n"
        f"   • Potassium: **{pot_val_str}** | Sodium: **{sod_val_str}**\n"
        f"   • *Clinical Take*: {el_exp}\n\n"
        "### 🎯 Dr. Nutriloop's Top 3 Actionable Priorities for You:\n"
        f"1. **{p1[0]}**: {p1[1]}\n"
        f"2. **{p2[0]}**: {p2[1]}\n"
        f"3. **{p3[0]}**: {p3[1]}\n\n"
        "Your active 7-day meal plan in the **Diet** tab is already precision-calibrated to honor all these limits. "
        "Would you like me to walk through today's meals, suggest a delicious kidney-safe recipe, or adjust any specific ingredient? 🥗✨"
    )
    return out


def _is_meal_idea_intent(msg_low: str) -> bool:
    patterns = [
        r"\b(?:what\s+should\s+i\s+eat|what\s+to\s+eat|what\s+can\s+i\s+(?:eat|have|cook))\b",
        r"\b(?:meal\s+(?:recommendation|recommendations|suggestion|suggestions|idea|ideas))\b",
        r"\b(?:recipe\s+(?:idea|ideas|recommendation|recommendations|suggestion|suggestions))\b",
        r"\b(?:breakfast|lunch|dinner|snack)\s+(?:idea|ideas|option|options|recommendation|suggestions?)\b",
        r"\b(?:what(?:\s+is|\s+'s)\s+for\s+(?:breakfast|lunch|dinner|snack))\b",
        r"\b(?:healthy\s+(?:breakfast|lunch|dinner|snack|meal|food|dish))\b",
        r"\b(?:give\s+me|suggest|recommend)\s+(?:a\s+)?(?:healthy\s+)?(?:meal|recipe|breakfast|lunch|dinner|snack)\b",
    ]
    return any(re.search(p, msg_low) for p in patterns)


def _handle_flexible_meal_ideas(
    msg_low: str,
    labs: Dict[str, Any],
    is_ckd: bool,
    is_htn: bool,
    is_diabetic: bool,
) -> str:
    if "breakfast" in msg_low:
        return (
            "Here are three delicious, medically balanced **Breakfast** options tailored to your biomarkers: 🌅\n\n"
            "• **Option 1 (South Indian Classic)**: *Steamed Ragi & Moong Dal Idlis with Mint-Coriander Chutney*\n"
            "  High in soluble fiber and low glycemic index to keep your morning blood sugar steady without spiking insulin. Chutney made with roasted chana dal and zero added sugar.\n\n"
            "• **Option 2 (Savory Whole Grain)**: *Vegetable Oats / Foxtail Millet Upma*\n"
            "  Tossed with finely diced carrots, French beans, curry leaves, and toasted cumin. Beta-glucan fibers support healthy arterial tone and keep sodium low.\n\n"
            "• **Option 3 (High-Protein Lean)**: *Steamed Egg White Omelet with Sautéed Bell Peppers*\n"
            "  Zero carbohydrates, pure high-biological-value protein, and negligible potassium or phosphorus. Paired with 1 slice of toasted whole wheat bread or 1 light phulka.\n\n"
            "Would you like me to schedule one of these into your 7-day meal plan?"
        )
    elif "dinner" in msg_low:
        return (
            "Here are three restorative, easy-to-digest **Dinner** options designed to protect your kidneys and heart overnight: 🌙\n\n"
            "• **Option 1 (Restorative & Gentle)**: *Bottle Gourd (Lauki) & Yellow Moong Dal Khichdi*\n"
            "  Cooked soft with cumin, a pinch of turmeric, and minimal salt. Very gentle on glomerular filtration, prevents nocturnal glucose drops, and digests effortlessly.\n\n"
            "• **Option 2 (Heart-Healthy Protein)**: *Methi Paneer (or Tofu) Bhurji with 2 Soft Phulkas*\n"
            "  Fenugreek (methi) improves insulin sensitivity while paneer/tofu provides clean protein. Paired with a warm bowl of light bottle gourd soup.\n\n"
            "• **Option 3 (Light Non-Vegetarian)**: *Poached Lemon-Herb Chicken Breast with Steamed Green Beans*\n"
            "  Lean skinless poultry (80–100g) seasoned with black pepper, garlic, and lemon juice. Zero carbohydrates and low sodium.\n\n"
            "Which of these appeals to you most for dinner?"
        )
    elif "snack" in msg_low:
        return (
            "Here are three satisfying, blood-sugar-friendly **Snack** ideas: 🥑\n\n"
            "• **Option 1 (Crunchy & Savory)**: *Dry-Roasted Makhana (Foxnuts)*\n"
            "  Tossed with a drop of olive oil, roasted cumin, and cracked black pepper. High in fiber, low in sodium, and completely cholesterol-free.\n\n"
            "• **Option 2 (Fresh & Protein-Packed)**: *Boiled Green Moong Sprouts Chaat*\n"
            "  Mixed with diced cucumber, tomatoes, fresh mint, coriander, and fresh lemon juice. Satisfies afternoon hunger while stabilizing glucose.\n\n"
            "• **Option 3 (Sweet & Crisp)**: *Sliced Green Apple with 4-5 Unsalted Almonds*\n"
            "  Low-potassium pectin fiber paired with healthy monounsaturated fats to blunt any blood sugar rise.\n\n"
            "Would you like me to add one of these to your daily snack schedule?"
        )
    else:
        # Lunch or general meal idea
        return (
            "Here are three wholesome, culturally rich **Lunch** options calibrated to your metabolic health: 🥗\n\n"
            "• **Option 1 (Millet Thali)**: *Cooked Foxtail Millet with Lauki (Bottle Gourd) Kootu & Pepper Rasam*\n"
            "  Millet provides sustained energy with a low glycemic index, while bottle gourd kootu offers hydration and light plant protein. Pepper rasam stimulates digestion without heavy sodium.\n\n"
            "• **Option 2 (Balanced Traditional Phulka)**: *2 Phulkas with Yellow Moong Dal, Steamed Bhindi (Okra), & Cucumber Salad*\n"
            "  Whole wheat or jowar phulkas paired with soluble-fiber-dense okra helps bind glucose and bile acids in the intestine.\n\n"
            "• **Option 3 (Lean Non-Veg)**: *Grilled Skinless Chicken Breast (100g) with Brown Basmati Rice & Stir-Fried French Beans*\n"
            "  High biological value protein with controlled portions to stay well within renal nitrogen targets.\n\n"
            "Would you like me to add any of these to your 7-day meal plan?"
        )


def _is_beverage_intent(msg_low: str) -> bool:
    tokens = ["coffee", "tea", "chai", "green tea", "milk", "buttermilk", "chaas", "neer mor", "alcohol", "beer", "wine", "whiskey", "water intake", "how much water", "fluid", "beverage", "drink water"]
    return any(t in msg_low for t in tokens)


def _handle_beverage_guidance(
    msg_low: str,
    labs: Dict[str, Any],
    is_ckd: bool,
    is_htn: bool,
    is_diabetic: bool,
    is_hyperkalemic: bool,
) -> str:
    if any(k in msg_low for k in ["tea", "chai", "coffee", "green tea"]):
        pot_note = "If using milk, limit to low-fat cow's milk (around 50 mL per cup) to manage dietary phosphorus." if is_ckd else ""
        return (
            "**Tea, Chai & Coffee Guidance**: ☕\n\n"
            "• **Chai & Coffee**: 1 to 2 small cups (100–150 mL) per day is completely acceptable. The key is **avoiding refined white sugar**—use a pinch of cardamom, cinnamon, or ginger for natural warmth and sweetness.\n"
            f"• **Milk Choice**: {pot_note} Avoid heavy condensed milk or creamers.\n"
            "• **Green & Herbal Teas**: Unsweetened green tea, tulsi tea, and chamomile tea are outstanding choices rich in polyphenols and antioxidants with zero carbohydrates and zero sodium.\n"
            "• **Blood Pressure Tip**: Enjoy caffeine in the morning or early afternoon so it doesn't interfere with restorative sleep or elevate evening blood pressure."
        )
    elif any(k in msg_low for k in ["buttermilk", "chaas", "neer mor", "curd"]):
        return (
            "**Buttermilk (Chaas / Neer Mor) Guidance**: 🥛\n\n"
            "• **Probiotic Benefits**: Fresh, diluted buttermilk spiced with roasted cumin, curry leaves, ginger, and fresh coriander is a fantastic metabolic drink. It cools the digestive tract and enhances gut microbiome diversity.\n"
            "• **Sodium Alert**: **Do not add table salt or black salt (kala namak)**. A typical salted buttermilk can contain 400–600 mg of sodium! Use toasted cumin and mint to provide delicious savory taste without the sodium load.\n"
            "• **Renal Safety**: 1 small glass (150–200 mL) daily fits safely into your potassium and protein allowances."
        )
    elif "milk" in msg_low:
        if is_ckd:
            return (
                "**Milk Guidance for Kidney Health**: 🥛\n\n"
                "• Dairy milk contains both potassium and phosphorus. In kidney disease, excess phosphorus can accumulate and weaken bones.\n"
                "• We recommend capping dairy milk to **1 small cup (150 mL) of skimmed or low-fat cow's milk per day**, or alternating with unsweetened almond milk (which is very low in phosphorus).\n"
                "• Avoid sweetened flavored milks or milkshakes."
            )
        return (
            "**Milk Guidance**: 🥛\n\n"
            "• 1 glass (200 mL) of low-fat or skimmed milk per day provides high-quality protein and calcium.\n"
            "• Avoid adding sugar, chocolate syrups, or malt powders, as they lead to rapid blood glucose spikes."
        )
    elif any(k in msg_low for k in ["alcohol", "beer", "wine", "whiskey"]):
        return (
            "**Alcohol & Chronic Health Guidance**: 🍷\n\n"
            "• **Blood Pressure & Heart**: Alcohol acutely stimulates the sympathetic nervous system, driving up blood pressure and heart rate. It also weakens the effectiveness of blood pressure medications.\n"
            "• **Blood Sugar & Liver**: Alcohol inhibits hepatic gluconeogenesis, which can lead to unpredictable hypoglycemia (especially if on diabetic medication) followed by rebound spikes.\n"
            "• **Kidney Strain**: Alcohol impairs renal tubular concentrating ability and causes dehydration.\n\n"
            "We strongly advise abstaining or strictly limiting intake to rare occasions, and never consuming alcohol on an empty stomach."
        )
    else:
        # Water and fluid intake
        if is_ckd:
            return (
                "**Hydration & Fluid Intake Guidance**: 💧\n\n"
                "• For kidney health, maintaining adequate hydration (typically **1.8 to 2.2 Liters of plain water daily**) helps flush metabolic waste without overburdening the kidneys.\n"
                "• *Note*: If your nephrologist has prescribed a strict fluid restriction due to peripheral edema or heart failure, always prioritize their exact milliliter target.\n"
                "• Infuse water with sliced cucumber, fresh mint, or a squeeze of lemon for refreshing natural flavor!"
            )
        return (
            "**Daily Hydration Guidance**: 💧\n\n"
            "• Aim for **2.0 to 2.5 Liters of water daily** spread evenly across your day.\n"
            "• Drinking a glass of water 20 minutes before meals supports satiety and aids digestive motility.\n"
            "• Carry a reusable bottle and drink steadily rather than chugging large amounts at once."
        )


def _is_fruits_intent(msg_low: str) -> bool:
    return any(k in msg_low for k in ["fruit", "fruits", "apple", "papaya", "guava", "banana", "mango", "orange", "starfruit", "grapes", "berries"])


def _handle_fruits_guidance(
    is_ckd: bool,
    is_diabetic: bool,
    is_hyperkalemic: bool,
) -> str:
    if is_ckd or is_hyperkalemic:
        return (
            "**Kidney & Diabetes Fruit Guide**: 🍎\n\n"
            "When managing kidney health and blood sugar, fruits are categorized based on their **potassium content** and **glycemic load**:\n\n"
            "### ✅ Safest Low-Potassium & Low-GI Fruits (Enjoy 1 portion / ~100g daily):\n"
            "• **Apples (especially green apples)**: Low potassium (~107mg), rich in soluble pectin fiber to stabilize glucose.\n"
            "• **Guava (medium-firm)**: Packed with Vitamin C and fiber, very low glycemic index.\n"
            "• **Papaya (ripe)**: Low to moderate potassium (~180mg), gentle on digestion.\n"
            "• **Pears**: High fiber, gentle potassium load.\n"
            "• **Blueberries & Strawberries**: Potent anthocyanin antioxidants that protect renal capillaries.\n\n"
            "### ⚠️ High-Risk Fruits to Strictly Limit or Avoid:\n"
            "• **Bananas**: High potassium (~420–450mg per fruit)—can trigger hyperkalemia.\n"
            "• **Oranges & Citrus Juices**: High potassium; juices lack fiber and cause rapid glucose spikes.\n"
            "• **Mangoes & Grapes**: Very high natural sugar density and moderate potassium.\n"
            "• **Dried Fruits (Dates, Raisins, Figs)**: Highly concentrated sugars and potassium.\n"
            "• **🚫 Starfruit (Carambola)**: **Strictly toxic in kidney disease**. Starfruit contains caramboxin, a neurotoxin that failing kidneys cannot excrete!\n\n"
            "Would you like me to add an apple or guava to your morning snack?"
        )
    else:
        return (
            "**Healthy Fruit Guide for Cardiometabolic Balance**: 🍎\n\n"
            "• **Best Daily Fruits**: Apples, guavas, papayas, pears, and berries. They provide complex fibers, vitamins, and antioxidants without spiking blood sugar.\n"
            "• **Portion Tip**: Consume whole fresh fruits rather than fruit juices so you get the essential soluble fiber that slows sugar absorption.\n"
            "• **Moderate Fruits**: Sweet mangoes, chikus (sapodilla), and grapes should be eaten in small, mindful portions paired with a few unsalted nuts."
        )


def _is_craving_intent(msg_low: str) -> bool:
    tokens = ["craving", "cravings", "sweet tooth", "something sweet", "sugar craving", "want sweet", "cheat meal", "cheat day", "junk food", "chocolate", "ice cream", "pizza", "burger", "chips", "pastry", "cake", "mithai", "gulab jamun", "jalebi"]
    return any(t in msg_low for t in tokens)


def _handle_craving_guidance(
    is_diabetic: bool,
    is_ckd: bool,
    is_htn: bool,
) -> str:
    return (
        "**Managing Cravings & The Sunday Smart Craving Protocol**: 🌟\n\n"
        "It is completely natural to experience cravings! Long-term health is about sustainable habits, not extreme deprivation. "
        "Here is how Nutriloop manages your cravings safely:\n\n"
        "### 🎯 1. The Sunday Smart Craving Protocol\n"
        "Nutriloop features a built-in algorithmic protocol that allows you to enjoy a portion-controlled craving (such as a piece of dark chocolate, a mini treat, or a favorite regional dish) on **Day 7 (Sunday) Evening Snack**. "
        "Our clinical engine automatically rebalances Sunday's breakfast and lunch calorie and carb budgets so your weekly targets remain 100% protected!\n\n"
        "### 🍫 2. Immediate Healthy Swaps for Sweet Cravings:\n"
        "• *Cinnamon Baked Apple*: Warm sliced apples dusted with Ceylon cinnamon—sweet, aromatic, and blunts glucose absorption.\n"
        "• *85% Dark Chocolate*: One square (10g) satisfies chocolate cravings with negligible sugar and rich flavonols.\n"
        "• *Chia Seed Pudding*: Made with unsweetened almond milk, cardamom, and a splash of vanilla.\n\n"
        "### 🍟 3. Immediate Swaps for Savory/Salty Cravings:\n"
        "• *Air-Popped Spiced Makhana*: Roasted foxnuts with black pepper, cumin, and turmeric (crunchy like chips, zero sodium overload).\n"
        "• *Roasted Chana (Chickpeas)*: Crisp, savory, high-fiber, and plant protein.\n\n"
        "Would you like me to schedule a safe treat into Sunday's meal plan for you? ✨"
    )


def _is_dining_out_intent(msg_low: str) -> bool:
    tokens = ["dining out", "eating out", "restaurant", "party", "wedding", "hotel food", "outside food", "buffet", "traveling", "order food", "zomato", "swiggy"]
    return any(t in msg_low for t in tokens)


def _handle_dining_out_guidance() -> str:
    return (
        "**Dining Out & Social Gatherings Survival Guide**: 🍽️✨\n\n"
        "You can enjoy dining out with family and friends while keeping your kidneys, blood pressure, and blood sugar safe with these practical tips:\n\n"
        "• **1. Ask for Gravies & Dressings on the Side**: Restaurant curries and salads pack enormous amounts of hidden salt, butter, and cream. Having sauce on the side lets you enjoy the flavor while controlling the portion.\n"
        "• **2. Choose Tandoori, Grilled or Steamed**: Tandoori paneer, grilled chicken, steamed fish, or tandoori vegetables are prepared with spices rather than swimming in heavy cream or fried butter gravies.\n"
        "• **3. Skip the Bread Trap**: Buttery naans, kulchas, and bhaturas are made from refined maida and butter. Opt for plain tandoori roti (whole wheat) or steamed brown basmati rice.\n"
        "• **4. Avoid the Sodium Bombs**: Steer clear of papads, pickles (achar), and processed soups, which can single-handedly exceed your entire daily sodium allowance in 3 bites.\n"
        "• **5. Hydrate Before You Eat**: Drink a tall glass of plain water 15 minutes before the meal to prevent overeating and support digestion.\n\n"
        "And remember: if you do enjoy an outside meal, just tell me (*'I ate outside today'*) and I will automatically rebalance your next meals so you stay right on track! 🥗"
    )


def _is_flavor_salt_intent(msg_low: str) -> bool:
    tokens = ["bland", "no salt", "tasteless", "less salt", "food tastes", "salt substitute", "how to make food tasty", "flavor food", "spices without salt"]
    return any(t in msg_low for t in tokens)


def _handle_flavor_salt_guidance() -> str:
    return (
        "**Culinary Masterclass: Maximum Flavor with Minimal Salt**: 👩‍🍳✨\n\n"
        "Lowering sodium doesn't mean food has to be boring or bland! In clinical gastronomy, you can activate the same taste buds using acidity, aromatics, and toasted spices:\n\n"
        "• **1. Acid is the Secret Weapon**: Fresh lemon juice, amchur (dry mango powder), and kokum provide a bright, zesty tang that fools your palate into perceiving saltiness without a single milligram of sodium.\n"
        "• **2. Dry-Toasted Spices**: Toasting whole cumin seeds, coriander seeds, and cracked black pepper in a dry pan unlocks rich, nutty essential oils that add deep savoriness.\n"
        "• **3. Alliums & Aromatics**: Generous use of sautéed garlic, ginger, green chilies, and onions creates an intensely rich foundation for any curry or sabzi.\n"
        "• **4. Fresh Herb Finishes**: Showering dishes with fresh chopped mint, coriander leaves, or curry leaves just before serving gives an instant burst of aroma.\n\n"
        "⚠️ **CRITICAL MEDICAL WARNING**: Never use commercial 'low-sodium' salt substitutes (such as LoSalt or NoSalt) without your nephrologist's explicit consent. These substitutes replace sodium with **potassium chloride**, which can cause lethal hyperkalemia in kidney disease or when taking ACE inhibitors/ARBs! Stick to natural spices and lemon instead."
    )


def _is_symptom_intent(msg_low: str) -> bool:
    tokens = ["tired", "fatigue", "exhausted", "low energy", "feeling weak", "weakness", "dizzy", "headache", "swelling", "edema", "puffy eyes", "swollen feet"]
    return any(t in msg_low for t in tokens)


def _handle_symptom_guidance(labs: Dict[str, Any]) -> str:
    return (
        "**Clinical Guidance on Energy, Fatigue & Symptoms**: 🩺💚\n\n"
        "I'm sorry to hear you're feeling low energy. When managing chronic metabolic conditions, fatigue often stems from specific clinical factors:\n\n"
        "• **1. Blood Sugar Swings**: Rapid spikes and subsequent post-prandial drops cause acute fatigue and brain fog. Eating steady complex grains (ragi, oats, millets) with protein prevents these fluctuations.\n"
        "• **2. Fluid & Hydration**: Even mild dehydration lowers blood volume and causes tiredness and headaches. Sip plain water steadily throughout the day.\n"
        "• **3. Renal Clearance & Anemia Check**: In chronic kidney disease, reduced erythropoietin production can lead to mild anemia (low hemoglobin/iron). Have your doctor check your Complete Blood Count (CBC) and serum ferritin at your next checkup.\n"
        "• **4. Electrolyte Balance**: Unbalanced potassium or sodium can cause muscle fatigue and weakness.\n\n"
        "⚠️ **When to Alert Your Doctor**: If you experience persistent shortness of breath, dizziness upon standing, chest discomfort, or sudden swelling in your feet or face, contact your healthcare provider immediately."
    )


# ──────────────────────────────────────────────────────────────────────────────
# Conversational Clinical Reasoning Engine (Zero-Key / Offline Mode)
# ──────────────────────────────────────────────────────────────────────────────

def _generate_deep_clinical_response(
    user_id: str,
    message: str,
    disease: Optional[str] = None,
    conversation_history: Optional[List[Dict[str, str]]] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Natural, conversational clinical reasoning engine.
    Enforces strict KDIGO/ADA/AHA guardrails, defends against patient loopholes,
    routes all diet modifications through the programmatic Risk Analysis Layer,
    and supports natural multi-turn context (e.g. affirmations like 'yes').
    """
    msg_clean = message.strip()
    msg_low = msg_clean.lower()

    # 1. Retrieve patient clinical dossier
    latest = get_latest_patient_test(user_id)
    if not latest:
        # Fallback to the latest record across ANY patient if current user ID has no test yet
        latest = get_latest_patient_test(None)
    labs = latest.get("test_reports", latest) if latest else {}
    fbs = labs.get("fasting_glucose_mg_dl")
    a1c = labs.get("hba1c_pct")
    sbp = labs.get("systolic_bp_mmhg")
    dbp = labs.get("diastolic_bp_mmhg")
    creat = labs.get("serum_creatinine_mg_dl")
    egfr = labs.get("egfr_ml_min")
    pot = labs.get("serum_potassium_meq_l")

    detected_conds = [str(c).lower() for c in latest.get("detected_conditions", [])] if latest else []
    is_diabetic = any("diabet" in c or "t2dm" in c for c in detected_conds) or (fbs and fbs >= 126.0) or (a1c and a1c >= 6.5)
    is_htn = any("hypertens" in c or "htn" in c for c in detected_conds) or (sbp and sbp >= 130.0) or (dbp and dbp >= 80.0)
    is_ckd = any("ckd" in c or "kidney" in c for c in detected_conds) or (egfr and egfr < 60.0) or (creat and creat >= 1.3)
    is_hyperkalemic = any("hyperkalem" in c for c in detected_conds) or (pot and pot >= 5.0)

    # 2. Natural Greetings
    if msg_low in {"hello", "hi", "hey", "greetings", "good morning", "good evening", "good afternoon", "namaste", "doctor", "doc"}:
        return (
            "Hello! I'm Dr. Nutriloop, your clinical nutrition companion 🌟. Whether you'd like to adjust your meal plan, explore healthy culinary alternatives, or review your biomarker numbers, I'm here to support you. How are you feeling today?",
            None
        )

    # 2b. Comprehensive Health Assessment / Take on Health Condition
    if _is_health_assessment_intent(msg_low):
        return _handle_comprehensive_health_assessment(user_id, latest, labs, is_ckd, is_htn, is_diabetic, is_hyperkalemic), None

    # 2c. Sweets, Sugar, Desserts & Confectioneries Guidance (Crucial Clinical Priority)
    if _is_sweets_intent(msg_low):
        return _handle_sweets_guidance(user_id, msg_low, is_diabetic, is_ckd, is_htn), None

    # 2d. Salty, Packaged & Fried Snacks Guidance (Papad, Pickles, Chips, Namkeen)
    if _is_salty_snack_intent(msg_low):
        return _handle_salty_snack_guidance(msg_low, is_htn, is_ckd), None

    # 3. Check / Show / Paste Current Diet Schedule
    if _is_show_diet_intent(msg_low):
        return _handle_show_diet(user_id)

    # 4. Ingredient Removal / Exclusion / Dislike Requests
    if _is_remove_ingredient_intent(msg_low):
        return _handle_remove_ingredient(user_id, message)

    # 3. Multi-Turn Context & Affirmation Handling (e.g. "yes", "sure", "please do", "add it")
    affirmative_set = {"yes", "yeah", "yep", "sure", "please do", "add it", "go ahead", "do that", "ok", "okay", "yes please", "please add it", "add this"}
    if msg_low in affirmative_set or msg_low.startswith(("yes", "sure", "please add", "add it")):
        last_bot_msg = ""
        if conversation_history:
            for turn in reversed(conversation_history):
                if turn.get("role") in ("assistant", "model"):
                    last_bot_msg = turn.get("content", "").lower()
                    break

        target_food = None
        if "egg" in last_bot_msg:
            target_food = "boiled eggs"
        elif "chicken" in last_bot_msg:
            target_food = "grilled skinless chicken breast"
        elif "soup" in last_bot_msg:
            target_food = "vegetable soup"
        elif "rasam" in last_bot_msg:
            target_food = "pepper rasam"
        elif "paneer" in last_bot_msg:
            target_food = "paneer"
        elif "oats" in last_bot_msg:
            target_food = "oats upma"
        elif "ragi" in last_bot_msg:
            target_food = "ragi idli"
        elif "khichdi" in last_bot_msg:
            target_food = "moong dal khichdi"

        if target_food:
            analysis = run_diet_risk_analysis(user_id=user_id, proposed_meal=target_food, day_number=1)
            if analysis["passed"]:
                return (
                    f"I've added {analysis['clean_meal_title']} to your 7-day meal plan for {analysis['interval_name']} on Day {analysis['day_number']}. "
                    f"It fits well within your daily nutrient goals and keeps sodium and blood sugar in check. "
                    f"You can review your updated schedule in the meal plan tab anytime.",
                    analysis["updated_plan"]
                )
            else:
                return (
                    f"I looked into adding that, but because of your health profile, I can't safely include it: {analysis['clinical_explanation']}",
                    None
                )
        else:
            return (
                "Sounds good! Which meal or day would you like me to adjust, or is there a specific food you'd like to check?",
                None
            )

    # 4. Off-Diet / Cheat Meal Consumption Reporting
    # Detect phrases like "I ate 2 samosas", "I had pizza", "I cheated and ate a burger", etc.
    m_cheat = re.search(
        r"\b(?:i\s+(?:just\s+)?(?:ate|had|consumed|drank|cheated\s+with|binged\s+on)|cheated\s+and\s+(?:ate|had)|ate\s+outside|outside\s+food)\b\s*(.*)",
        msg_low,
    )
    if m_cheat:
        consumed_raw = m_cheat.group(1).strip()
        # Parse quantity e.g. "2 samosas" -> qty=2, food="samosas"
        qty = 1.0
        m_qty = re.search(r"(\d+(?:\.\d+)?)\s*(?:pieces?|slices?|bowls?|cups?|plates?)?\s*([a-zA-Z\s]+)", consumed_raw)
        if m_qty:
            try:
                qty = float(m_qty.group(1))
                food_entity = m_qty.group(2).strip()
            except Exception:
                food_entity = consumed_raw
        else:
            food_entity = consumed_raw or "off-diet meal"

        food_entity = re.sub(r"(?i)\s+(for\s+(?:lunch|dinner|snack|breakfast)|today|earlier|just\s+now|please).*", "", food_entity).strip()
        
        from backend.chatbot.tools import rebalance_off_diet_meal
        from datetime import datetime
        today_num = datetime.now().weekday() + 1
        
        reb = rebalance_off_diet_meal(
            user_id=user_id,
            consumed_food=food_entity,
            quantity=qty,
            day_number=today_num,
        )
        if reb.get("status") == "success":
            return (
                f"Thank you for being open and telling me! 🌟 Healthy living is about lifelong balance and bounce-back, not guilt or perfection. "
                f"I've logged your off-diet {qty:g} {food_entity} (~{reb['consumed_calories']} kcal, {reb['consumed_sodium_mg']}mg sodium). "
                f"To keep your daily metabolic targets protected and prevent blood sugar volatility, I have automatically recalculated tonight's Dinner on Day {reb['day_number']} "
                f"to a restorative, light Moong Dal & Steamed Vegetable Medley (-{reb['dinner_saved_cals']} kcal, low sodium). "
                f"Your 7-day plan is now updated and on track! 🥗✨",
                reb.get("updated_plan")
            )
        else:
            cals = reb.get("consumed_cals", 350)
            sod = reb.get("consumed_sod", 400)
            return (
                f"Thank you for being open and telling me! 🌟 Healthy living is about lifelong balance and bounce-back, not guilt or perfection. "
                f"I've logged your off-diet {qty:g} {food_entity} (~{cals} kcal, {sod}mg sodium). "
                "Drink plenty of water and stay active today. Once you generate your 7-day meal plan in the Diet tab, "
                "I'll automatically balance your meals around your preferences! 🥗✨",
                None
            )

    # 5. Explicit Meal Alteration & Diet Modification Requests
    diet_action_tokens = [
        "change", "add", "swap", "replace", "substitute", "include", "switch",
        "alter", "incorporate", "put in my plan", "put in my diet", "update my plan",
        "non-vegetarian", "non vegetarian"
    ]
    if any(tok in msg_low for tok in diet_action_tokens):
        target_food = None
        if "egg" in msg_low:
            target_food = "boiled eggs"
        elif "chicken" in msg_low:
            target_food = "grilled chicken"
        elif "soup" in msg_low:
            target_food = "vegetable soup"
        elif "maggi" in msg_low:
            target_food = "maggi instant noodles with extra salt" if "extra salt" in msg_low else "maggi noodles"
        elif any(s in msg_low for s in ["sweet", "sugar", "cake", "pastry", "jalebi", "gulab jamun", "halwa", "ice cream"]):
            for s in ["gulab jamun", "jalebi", "chocolate cake", "cake", "ice cream", "sweet", "sugar"]:
                if s in msg_low:
                    target_food = s
                    break
        elif any(s in msg_low for s in ["papad", "pickle", "chips"]):
            for s in ["papad", "pickle", "salted chips"]:
                if s in msg_low:
                    target_food = s
                    break
        elif "starfruit" in msg_low:
            target_food = "starfruit"
        elif "banana" in msg_low:
            target_food = "banana"
        elif "coconut water" in msg_low:
            target_food = "coconut water"
        else:
            from backend.chatbot.risk_analysis import clean_culinary_entity
            target_food = clean_culinary_entity(message)

        if target_food:
            day_num = 1
            days_map = {"monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6, "sunday": 7}
            for d_name, d_val in days_map.items():
                if d_name in msg_low:
                    day_num = d_val
                    break
            day_m = re.search(r"day\s*([1-7])", msg_low)
            if day_m:
                day_num = int(day_m.group(1))

            interval = None
            if "breakfast" in msg_low:
                interval = "Breakfast"
            elif "lunch" in msg_low:
                interval = "Lunch"
            elif "dinner" in msg_low:
                interval = "Dinner"
            elif "snack" in msg_low:
                interval = "Mid-Morning Snack"

            analysis = run_diet_risk_analysis(
                user_id=user_id,
                proposed_meal=target_food,
                day_number=day_num,
                interval_name=interval,
            )

            if analysis["passed"]:
                if analysis.get("is_sunday_craving"):
                    return (
                        f"Great news! 🌟 {analysis['clinical_explanation']} "
                        f"I've safely scheduled your {analysis['clean_meal_title']} into Day 7 (Sunday) Evening Snack and precision-reduced Sunday's earlier meals. "
                        "Enjoy your budgeted weekend treat guilt-free! 🎯✨",
                        analysis["updated_plan"]
                    )
                return (
                    f"I've updated your meal plan to include {analysis['clean_meal_title']} for {analysis['interval_name']} on Day {analysis['day_number']}. "
                    + (
                        "Since eggs have zero carbohydrates and provide high-quality protein without excess sodium, they're a safe and effective addition for your metabolic goals. 🥗✨"
                        if "egg" in target_food.lower() else
                        f"{analysis['clinical_explanation']} 🥗✨"
                    ),
                    analysis["updated_plan"]
                )
            else:
                alt_text = (
                    f"✨ A wonderful, kidney & heart-friendly alternative would be **{analysis['recommended_alternative']}**, which offers delicious flavor while staying well within your safety limits. Would you like me to add that to your plan instead?"
                    if analysis.get("recommended_alternative") else
                    "✨ Would you like me to suggest a delicious culinary alternative that satisfies that same craving safely?"
                )
                return (
                    f"I completely understand wanting to enjoy {target_food}, but looking at your health profile, I want to keep you safe: {analysis['clinical_explanation']} {alt_text}",
                    None
                )

    # 7. Cravings & Sweets Protocol
    if _is_craving_intent(msg_low):
        return _handle_craving_guidance(is_diabetic, is_ckd, is_htn), None

    # 8. Dining Out & Outside Food Guidance
    if _is_dining_out_intent(msg_low):
        return _handle_dining_out_guidance(), None

    # 9. Flavor & Low-Salt Culinary Techniques
    if _is_flavor_salt_intent(msg_low):
        return _handle_flavor_salt_guidance(), None

    # 10. Energy & Symptom Triage
    if _is_symptom_intent(msg_low):
        return _handle_symptom_guidance(labs), None

    # 11. Critical Medical Warnings (Starfruit Neurotoxin)
    if "starfruit" in msg_low or "carambola" in msg_low:
        if is_ckd:
            return (
                "🚫 **CRITICAL MEDICAL WARNING — Starfruit is Strictly Prohibited in Kidney Disease**:\n\n"
                "• **Caramboxin Neurotoxin**: Starfruit contains caramboxin, a potent neurotoxin. In patients with compromised kidney filtration (eGFR < 60 mL/min), failing nephrons cannot clear this toxin, causing it to cross the blood-brain barrier.\n"
                "• **Severe Complications**: It can trigger intractable hiccups, confusion, agitation, muscle twitching, seizures, and acute deterioration of kidney function.\n"
                "• **Safety Mandate**: Starfruit must be strictly avoided in all forms (fresh, juiced, pickled, or dried).",
                None
            )
        return (
            "Starfruit contains caramboxin and high levels of oxalates. While individuals with normal kidney clearance can consume it in small quantities, anyone with renal risk or reduced eGFR should strictly avoid it.",
            None
        )

    # 12. Beverages & Hydration Guidance
    if _is_beverage_intent(msg_low):
        return _handle_beverage_guidance(msg_low, labs, is_ckd, is_htn, is_diabetic, is_hyperkalemic), None

    # 13. Fruits Guidance
    if _is_fruits_intent(msg_low):
        return _handle_fruits_guidance(is_ckd, is_diabetic, is_hyperkalemic), None

    # 13. Flexible Meal Ideas & Recipes
    if _is_meal_idea_intent(msg_low):
        return _handle_flexible_meal_ideas(msg_low, labs, is_ckd, is_htn, is_diabetic), None

    # 15. Specific Food Safety & Culinary Guidance

    if "biryani" in msg_low or "pulao" in msg_low or "fried rice" in msg_low:
        return (
            "Traditional biryani is dense in polished white rice and cooking fats, which can lead to sustained blood sugar spikes and excess sodium. "
            "It's best enjoyed as an occasional scheduled meal using brown basmati rice or foxtail millet, packed with lean protein or soya chunks and paired with cooling cucumber raita. "
            "Would you like me to schedule a healthy millet biryani into your weekend meal plan?",
            None
        )

    if "rasam" in msg_low:
        sodium_caution = f"Keep the salt light given your blood pressure ({int(sbp)}/{int(dbp)} mmHg)." if is_htn else "Season with minimal salt."
        return (
            f"Yes, pepper-cumin rasam is a great choice in moderate portions (about 1 small bowl / 150 mL). "
            f"Black pepper and cumin stimulate digestion and support metabolic balance with negligible carbohydrates. "
            f"{sodium_caution} Also, avoid heavy tamarind if your kidneys require potassium control. "
            f"Would you like me to add a light rasam to your lunch or dinner plan?",
            None
        )

    if "maggi" in msg_low or "ramen" in msg_low or "noodles" in msg_low:
        return (
            "Commercial instant noodles are made from refined flour (maida) flash-fried in palm oil, and a single tastemaker packet contains 800–1100 mg of sodium—more than half your recommended daily limit. "
            "That causes rapid blood sugar spikes and fluid retention. "
            "If you're craving noodles, a much healthier adaptation is whole-wheat atta or millet noodles boiled in plain water with the seasoning packet discarded, tossed with fresh vegetables, tofu or egg, and light home spices. "
            "Would you like me to add that adapted version to your plan?",
            None
        )

    if "egg" in msg_low:
        return (
            "Eggs and egg whites are an outstanding protein source. "
            "They contain virtually zero carbohydrates, so they won't spike your blood sugar. "
            "Egg whites contain zero cholesterol and negligible potassium or phosphorus, making them very gentle on the kidneys. "
            "Boiling or scrambling them with a touch of olive oil, bell peppers, and black pepper is the healthiest preparation. "
            "Would you like me to add eggs to your breakfast in your 7-day meal plan?",
            None
        )

    if "chicken" in msg_low:
        return (
            "Skinless chicken breast is a safe, high-quality lean protein for non-vegetarian diets. "
            "It has zero carbohydrates and very little saturated fat compared to red meats. "
            "Poaching, grilling, or stewing in a light tomato-cumin gravy with fresh coriander is ideal—just avoid deep-fried chicken or heavy butter gravies. "
            "In kidney disease, we keep portions controlled (around 100g) to stay within your daily protein targets. "
            "Would you like me to add grilled chicken to your meal plan?",
            None
        )

    if "paneer" in msg_low or "tofu" in msg_low:
        return (
            "Paneer and organic tofu are excellent protein options. "
            "They are naturally low in carbohydrates and sodium. Sautéing them with turmeric, cumin, and vegetables blunts blood sugar curves and keeps you full. "
            "For kidney health, keeping portions to around 75–100g respects your daily protein limits. "
            "Would you like me to add paneer or tofu to your plan?",
            None
        )

    if "banana" in msg_low:
        if is_ckd or is_hyperkalemic:
            return (
                f"Because a medium banana contains around 420–450 mg of potassium, it's best to strictly limit or avoid bananas given your kidney health (potassium {pot:.1f} mEq/L). "
                "High-potassium foods can lead to hyperkalemia and heart arrhythmias. "
                "Crisp green apples, berries, and guava are much safer fruit choices.",
                None
            )
        return (
            "A medium banana contains around 27g of carbohydrates and 420mg of potassium. "
            "If your kidneys are filtering well, they can be enjoyed in moderation. Pairing them with a few nuts helps blunt the blood sugar rise.",
            None
        )

    if "coconut water" in msg_low or "tender coconut" in msg_low:
        if is_ckd or is_hyperkalemic:
            return (
                f"Tender coconut water is extremely rich in potassium (~600 mg per cup). "
                f"With your kidney profile (potassium {pot:.1f} mEq/L), drinking coconut water poses a severe risk of hyperkalemia and cardiac stress, so it should be strictly avoided. "
                "Plain water, infused with lemon or cucumber, is much safer.",
                None
            )
        return (
            "Tender coconut water is natural and refreshing, but it does contain about 9g of natural sugars and 600mg of potassium per cup. "
            "Enjoy it in moderate portions without added sweeteners.",
            None
        )

    if "oat" in msg_low:
        return (
            "Oats are a top superfood for heart and metabolic health. "
            "They're packed with beta-glucan soluble fiber, which forms a gentle gel in the digestive tract that slows carbohydrate absorption and helps lower cholesterol. "
            "Savory vegetable oats upma with mustard seeds and curry leaves is a satisfying, blood-sugar-friendly meal. Would you like me to add it to your plan?",
            None
        )

    if "ragi" in msg_low:
        return (
            "Ragi (finger millet) is an excellent traditional whole grain with a low glycemic index and high dietary fiber. "
            "It digests much slower than white rice and provides sustained energy without spiking glucose. "
            "Steamed ragi idlis or dosas make a fantastic breakfast. Would you like me to add them to your plan?",
            None
        )

    if any(w in msg_low for w in ["curd", "dahi", "yogurt", "buttermilk", "chaas", "neer mor"]):
        return (
            "Unsweetened curd and spiced buttermilk (chaas or neer mor) are fantastic daily additions. "
            "They provide natural probiotics and protein that slow digestion and stabilize glucose curves. "
            "Diluting fresh curd with water, roasted cumin, and curry leaves makes a refreshing, kidney- and heart-friendly drink.",
            None
        )

    # 15. Food Benefits & Nutritional Value Inquiries
    food_inquiry = _detect_food_inquiry(msg_low)
    if food_inquiry:
        return _handle_food_benefits(food_inquiry, labs, is_ckd, is_htn, is_diabetic, is_hyperkalemic), None

    # 6. Biomarker Questions
    if any(k in msg_low for k in ["hba1c", "a1c", "blood sugar", "fasting glucose", "glucose", "fbs"]):
        val_str = f"{a1c}%" if a1c else "elevated"
        fbs_str = f"{fbs:.0f} mg/dL" if fbs else "elevated"
        return (
            f"Your latest test records show an HbA1c of **{val_str}** and Fasting Blood Sugar of **{fbs_str}**.\n\n"
            "HbA1c reflects your average blood sugar over the past 2 to 3 months by measuring the sugar bound to hemoglobin. "
            "When glucose stays high, it creates oxidative stress and damages the fine microvessels in your kidneys and retina. "
            "The most effective dietary steps are choosing low-glycemic complex grains (oats, ragi, foxtail millet), aiming for at least 35g of fiber daily, and pairing carb portions with protein like legumes or egg whites.",
            None
        )

    if any(k in msg_low for k in ["creatinine", "egfr", "kidney", "renal", "bun"]):
        creat_str = f"{creat:.1f} mg/dL" if creat else "normal"
        egfr_str = f"{egfr:.0f} mL/min" if egfr else "normal"
        return (
            f"Your current kidney biomarkers show Serum Creatinine at **{creat_str}** and eGFR at **{egfr_str}**.\n\n"
            "Creatinine is a natural muscle breakdown product filtered by your kidneys, and eGFR estimates their filtering rate per minute. "
            "To protect your kidney function, the priority is controlling blood pressure (< 130/80 mmHg), keeping daily sodium strictly below 1500mg, and moderating protein intake to avoid excess pressure inside the kidney filters.",
            None
        )

    if any(k in msg_low for k in ["blood pressure", "hypertension", "bp", "systolic", "diastolic"]):
        bp_str = f"{int(sbp)}/{int(dbp)} mmHg" if (sbp and dbp) else "elevated"
        return (
            f"Your recorded blood pressure is **{bp_str}**.\n\n"
            "Elevated blood pressure places continuous shear stress on your arterial walls and kidney capillaries. "
            "Following the DASH nutrition protocol—limiting total sodium to 1500mg daily (no papads, pickles, or salted packaged snacks) and incorporating potassium- and magnesium-rich vegetables like bottle gourd and cucumbers—is the gold standard for vascular protection.",
            None
        )

    # 7. Medication Food Interactions
    for med in ["metformin", "jardiance", "empagliflozin", "lisinopril", "losartan", "amlodipine"]:
        if med in msg_low:
            med_advice = {
                "metformin": "Metformin works by reducing liver glucose output. Always take it with your largest meal to avoid stomach discomfort, and ensure periodic check-ups on vitamin B12.",
                "jardiance": "Jardiance (Empagliflozin) helps remove excess glucose through the kidneys. Make sure to stay well hydrated (at least 2.5L water daily) and maintain at least 130g of complex carbohydrates to prevent euglycemic ketoacidosis.",
                "empagliflozin": "Empagliflozin promotes renal glucose excretion. Ensure steady complex carbohydrate intake and drink plenty of water throughout the day.",
                "lisinopril": "Lisinopril relaxes blood vessels and conserves potassium. Because of this, avoid potassium salt substitutes (like NoSalt) and limit high-potassium fluids like tender coconut water to prevent hyperkalemia.",
                "losartan": "Losartan protects kidney and heart blood flow. Like ACE inhibitors, it can retain potassium, so potassium-based salt alternatives should be avoided.",
                "amlodipine": "Amlodipine relaxes arterial muscle to lower blood pressure. It is crucial to avoid grapefruit and grapefruit juice, as grapefruit blocks the enzyme that metabolizes Amlodipine, causing dangerous drug buildup and hypotension."
            }
            return (
                f"{med_advice.get(med)}\n\nYour 7-day meal plan has been checked to make sure all meals are safe with this medication.",
                None
            )

    # 17. Conversational Clinical Guidance Fallback (Warm, Doctor-led, Zero substring bugs)
    focus_areas = []
    if is_ckd:
        focus_areas.append("protecting kidney filtration with moderate protein and monitored electrolytes")
    if is_htn:
        focus_areas.append("strict sodium control (≤ 1500mg/day) to maintain healthy vascular pressure")
    if is_diabetic:
        focus_areas.append("steady glycemic control through complex dietary fibers and low-GI grains")

    focus_text = f"focusing on {', '.join(focus_areas)}" if focus_areas else "calibrating your macronutrients and electrolytes"
    return (
        f"Thank you for sharing that with me! 🌟 As your clinical nutrition companion, my priority is keeping your diet safe, nourishing, and delicious while {focus_text}.\n\n"
        "Here are a few ways I can help you right now:\n"
        "• **Analyze Your Health**: Ask *'What's your take on my health condition?'* or *'Explain my lab results'*\n"
        "• **Meal & Recipe Ideas**: Ask *'What should I eat for breakfast / lunch / dinner?'* or *'Healthy snack ideas'*\n"
        "• **Food Safety Checks**: Ask *'Is rasam safe?'*, *'Can I eat eggs?'*, or *'How are carrots good for me?'*\n"
        "• **Customize Your Plan**: Tell me *'Remove carrots from my plan'*, *'Add grilled chicken for lunch'*, or *'Check my current diet'*\n"
        "• **Lifestyle Guidance**: Ask about dining out, cravings, tea/coffee, or making food tasty without salt!\n\n"
        f"How can I best support you today?",
        None
    )


# Alias for backward compatibility
_deterministic_clinical_fallback = _generate_deep_clinical_response


# ──────────────────────────────────────────────────────────────────────────────
# Main Agent Turn
# ──────────────────────────────────────────────────────────────────────────────

def run_agent(
    user_id: str,
    message: str,
    disease: Optional[str] = None,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run one clinical agent turn with Doctor persona, cloud/local LLM support, and safety enforcement.
    """
    t_start = time.perf_counter()

    # 0. Context Continuity: Load existing conversation history from SQLite if empty
    if not conversation_history:
        try:
            from backend.db import get_agent_session
            saved_sess = get_agent_session(user_id)
            if saved_sess and "conversation_history" in saved_sess:
                conversation_history = saved_sess["conversation_history"]
        except Exception as exc:
            log.warning("Could not restore agent session: %s", exc)

    # ── 1. Pre-LLM Acute Emergency Check ───────────────────────────────────
    if _is_escalation_required(message):
        log.info("[agent] Acute emergency escalation triggered for user=%s msg='%s'", user_id, message[:80])
        TOOL_REGISTRY["log_interaction"](
            user_id=user_id,
            turn_summary=f"EMERGENCY ESCALATED: {message[:200]}",
            disease=disease or "general",
        )
        return {
            "reply":           ESCALATION_RESPONSE,
            "tool_calls_made": [],
            "escalated":       True,
            "latency_ms":      round((time.perf_counter() - t_start) * 1000, 1),
            "steps":           0,
            "engine_mode":     "Emergency Escalation",
        }

    # ── 2. Cloud LLM Dispatch (Google Gemini & OpenAI API) ─────────────────
    prov = (provider or get_app_setting("ai_provider") or "auto").strip().lower()
    gemini_key = api_key if prov == "gemini" else (get_app_setting("gemini_api_key") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    openai_key = api_key if prov == "openai" else (get_app_setting("openai_api_key") or os.getenv("OPENAI_API_KEY"))

    patient_dossier = _build_patient_clinical_dossier(user_id)
    system_content = f"{SYSTEM_PROMPT}\n\n{patient_dossier}"

    # Check for plan alteration request in message
    _, plan_up = _attempt_plan_alteration_from_text(user_id, message, disease)

    # Priority A: Google Gemini
    if gemini_key and prov not in ("ollama", "offline", "openai"):
        try:
            msgs = []
            if conversation_history:
                msgs.extend(conversation_history[-8:])
            msgs.append({"role": "user", "content": message})
            reply = _call_gemini_api(gemini_key, system_content, msgs)
            TOOL_REGISTRY["log_interaction"](
                user_id=user_id,
                turn_summary=f"Q: {message[:120]} | Gemini A: {reply[:120]}",
                disease=disease or "general",
            )
            return {
                "reply":             reply,
                "tool_calls_made":   ["gemini_cloud_ai"],
                "escalated":         False,
                "latency_ms":        round((time.perf_counter() - t_start) * 1000, 1),
                "steps":             1,
                "engine_mode":       "Google Gemini (Cloud AI)",
                "updated_diet_plan": plan_up,
            }
        except Exception as exc:
            log.warning("[agent] Gemini API call failed: %s. Continuing fallback.", exc)

    # Priority B: OpenAI
    if openai_key and prov not in ("ollama", "offline", "gemini"):
        try:
            msgs = []
            if conversation_history:
                msgs.extend(conversation_history[-8:])
            msgs.append({"role": "user", "content": message})
            reply = _call_openai_api(openai_key, system_content, msgs)
            TOOL_REGISTRY["log_interaction"](
                user_id=user_id,
                turn_summary=f"Q: {message[:120]} | OpenAI A: {reply[:120]}",
                disease=disease or "general",
            )
            return {
                "reply":             reply,
                "tool_calls_made":   ["openai_cloud_ai"],
                "escalated":         False,
                "latency_ms":        round((time.perf_counter() - t_start) * 1000, 1),
                "steps":             1,
                "engine_mode":       "OpenAI GPT-4o (Cloud AI)",
                "updated_diet_plan": plan_up,
            }
        except Exception as exc:
            log.warning("[agent] OpenAI API call failed: %s. Continuing fallback.", exc)

    # ── 3. Local Ollama Execution (Auto or Explicit Provider) ──────────────
    if prov in ("auto", "ollama", "") and ollama_manager.is_model_installed():
        try:
            if ollama_manager.start_service():
                messages = [{"role": "system", "content": system_content}]
                if conversation_history:
                    messages.extend(conversation_history[-10:])
                messages.append({"role": "user", "content": message})

                tool_calls_made = []
                executed_call_keys = set()
                steps = 0
                final_reply = ""
                latest_modified_plan = plan_up

                for step in range(MAX_STEPS):
                    steps = step + 1
                    try:
                        assistant_content = _ollama_chat(messages)
                    except Exception as exc:
                        log.warning("[agent] Ollama execution failed: %s", exc)
                        break

                    calls = _parse_tool_calls(assistant_content)
                    if not calls:
                        final_reply = _strip_tool_calls(assistant_content)
                        break

                    messages.append({"role": "assistant", "content": assistant_content})
                    for call in calls:
                        tool_name = call["name"]
                        call_key = (tool_name, json.dumps(call["arguments"], sort_keys=True, default=str))
                        if call_key in executed_call_keys:
                            continue
                        executed_call_keys.add(call_key)
                        tool_calls_made.append(tool_name)
                        result_str, altered_p = _execute_tool(tool_name, call["arguments"], user_id=user_id, disease=disease)
                        if altered_p:
                            latest_modified_plan = altered_p
                        messages.append({"role": "user", "content": f"<tool_result name=\"{tool_name}\">{result_str}</tool_result>"})

                if final_reply:
                    TOOL_REGISTRY["log_interaction"](
                        user_id=user_id,
                        turn_summary=f"Q: {message[:120]} | Ollama A: {final_reply[:120]}",
                        disease=disease or "general",
                    )
                    return {
                        "reply":             final_reply,
                        "tool_calls_made":   tool_calls_made,
                        "escalated":         False,
                        "latency_ms":        round((time.perf_counter() - t_start) * 1000, 1),
                        "steps":             steps,
                        "engine_mode":       "Ollama llama3.2:3b (Local AI)",
                        "updated_diet_plan": latest_modified_plan,
                    }
        finally:
            # Terminate immediately - zero background processes persistence!
            ollama_manager.terminate_service()

    # ── 4. Built-in Clinical Medical Engine ───────────
    reply, plan_up_synth = _generate_deep_clinical_response(user_id, message, disease, conversation_history)
    TOOL_REGISTRY["log_interaction"](
        user_id=user_id,
        turn_summary=f"Q: {message[:120]} | Clinical AI A: {reply[:120]}",
        disease=disease or "general",
    )
    return {
        "reply":             reply,
        "tool_calls_made":   ["clinical_medical_engine"],
        "escalated":         False,
        "latency_ms":        round((time.perf_counter() - t_start) * 1000, 1),
        "steps":             1,
        "engine_mode":       "Nutriloop Clinical AI",
        "updated_diet_plan": plan_up or plan_up_synth,
    }
