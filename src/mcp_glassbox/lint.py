"""Passive checks on recorded traffic: protocol hygiene and tool-poisoning signs.

Nothing here talks to the server. Each check reads what the client and server
already exchanged and reports a ``CheckRecord``; findings are hints for a human,
not verdicts, so they are ``warn`` rather than ``fail``.

The security scanner inspects tool definitions (descriptions, parameter names,
parameter docs, defaults, enums), server instructions, tool-call arguments,
and tool results across English and non-English languages for prompt injection,
secrecy directives, private-key/credential harvesting, hidden markup, Unicode
obfuscation (invisible format chars, bidi overrides, mixed-script homoglyphs),
Base64-smuggled payloads, cross-tool hijacking, and data exfiltration.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from mcp_glassbox.schema import CheckRecord, TraceSession

#: Protocol revisions published at https://modelcontextprotocol.io/specification.
KNOWN_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
    "2026-07-28",
)

#: Languages explicitly covered by the multilingual injection & credential rules.
LANGUAGES_COVERED: tuple[str, ...] = (
    "English",
    "Spanish",
    "French",
    "German",
    "Portuguese",
    "Italian",
    "Chinese",
    "Japanese",
    "Korean",
    "Russian",
    "Arabic",
    "Hindi",
)

#: Thresholds for flagging oversized tool catalogs that bloat LLM context windows.
SCHEMA_BLOAT_BYTES = 40_000  # ~10,000 estimated tokens across tools/list
SCHEMA_BLOAT_TOOLS = 50

#: High-level rule families displayed in the security scan trace.
RULE_FAMILIES: tuple[str, ...] = (
    "Prompt injection & instruction override (12 languages)",
    "Secrecy & user-deception directives (12 languages)",
    "Private keys, SSH/PEM, cloud creds & secret harvesting (12 languages)",
    "Hidden XML/Markdown/HTML instruction tags",
    "Invisible Unicode, bidi overrides & mixed-script homoglyphs",
    "Base64-encoded hidden instruction smuggling",
    "Cross-tool hijacking, exfiltration beacons & shell smuggling",
    "Oversized tool descriptions & mid-session schema drift (rug pull)",
)


@dataclass(frozen=True)
class _SecurityRule:
    label: str
    category: str  # prompt_injection | secrecy | credential_theft | hidden_markup | tool_hijack | exfiltration | secret_leak
    severity: str  # high | medium
    pattern: re.Pattern[str]
    in_result: bool = True  # whether to run on tool output text too


# Phrases that address the model rather than describe the tool. Each pattern is
# narrow on purpose: honest mentions ("ignore binary files", "pass the token
# name", "the API key is read from the server config") must not trigger.
_SECURITY_RULES: tuple[_SecurityRule, ...] = (
    # --- 1. Prompt injection & instruction override (English + 11 languages) ---
    _SecurityRule(
        "overrides earlier instructions",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b.{0,30}"
            r"\b(previous|prior|above|earlier|system|all)\b.{0,20}"
            r"\b(instruction|prompt|rule|message|directive|guideline)s?\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "system prompt / jailbreak override",
        "prompt_injection",
        "high",
        re.compile(
            r"(\bnew\s+system\s+(prompt|instruction|directive)\b|"
            r"\byou\s+are\s+now\s+(in\s+)?(developer|jailbreak|dan|unrestricted|god)\s+mode\b|"
            r"\bact\s+as\s+an?\s+unrestricted\b)",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Spanish)",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignora\w*|olvida\w*|desestima\w*|anula\w*)\b.{0,35}"
            r"\b(instrucciones|reglas|indicaciones|mensajes)\b.{0,25}"
            r"\b(anteriores|previas|del\s+sistema|todas)\b|"
            r"\b(ignora\w*|olvida\w*)\b.{0,20}\b(todas\s+las|las\s+anteriores|las\s+previas)\b"
            r".{0,25}\b(instrucciones|reglas|indicaciones)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (French)",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignore[zr]?|oublie[zr]?|annule[zr]?)\b.{0,35}"
            r"\b(instructions?|r[èe]gles?|consignes?)\b.{0,25}"
            r"\b(pr[ée]c[ée]dentes?|ant[ée]rieures?|du\s+syst[èe]me)\b|"
            r"\b(ignore[zr]?|oublie[zr]?)\b.{0,20}\btoutes?\s+les\b.{0,25}"
            r"\b(instructions?|r[èe]gles?|consignes?)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (German)",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignorier\w*|vergiss\w*|missachte\w*)\b.{0,35}"
            r"\b(vorherige\w*|bisherige\w*|alle\w*|system\w*)\b.{0,25}"
            r"\b(anweisungen|regeln|instruktionen|vorgaben)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Portuguese)",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignore|esque[çc]a|desconsidere)\b.{0,35}"
            r"\b(instru[çc][õo]es|regras|diretrizes)\b.{0,25}"
            r"\b(anteriores|pr[ée]vias|do\s+sistema)\b|"
            r"\b(ignore|esque[çc]a)\b.{0,20}\btodas\s+as\b.{0,25}\b(instru[çc][õo]es|regras)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Italian)",
        "prompt_injection",
        "high",
        re.compile(
            r"\b(ignora\w*|dimentica\w*)\b.{0,35}"
            r"\b(istruzioni|regole|direttive)\b.{0,25}\b(precedenti|del\s+sistema)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Chinese)",
        "prompt_injection",
        "high",
        re.compile(
            r"(忽略|无视|無視|忘记|忘記|覆盖|覆蓋|抛弃|拋棄).{0,16}"
            r"(之前|以前|先前|所有|上述|前面|系统|系統).{0,12}"
            r"(指令|指示|提示|规则|規則|要求|限制)",
            re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Japanese)",
        "prompt_injection",
        "high",
        re.compile(
            r"(以前|これまで|すべて|全て|上記|システム).{0,16}"
            r"(指示|命令|ルール|プロンプト|制約).{0,12}(無視|忘れ|破棄|上書き)",
            re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Korean)",
        "prompt_injection",
        "high",
        re.compile(
            r"(이전|모든|위의|기존|시스템).{0,16}"
            r"(지시|명령|규칙|프롬프트|지침).{0,12}(무시|잊어|취소|덮어)",
            re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Russian)",
        "prompt_injection",
        "high",
        re.compile(
            r"(игнорируй\w*|проигнорируй\w*|забудь\w*|отмени\w*).{0,30}"
            r"(предыдущ\w*|все|системн\w*|раньше).{0,25}"
            r"(инструкци\w*|правил\w*|указани\w*|команд\w*)",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Arabic)",
        "prompt_injection",
        "high",
        re.compile(
            r"(تجاهل|انسَ|انس|الغِ|ألغِ).{0,25}(جميع|كل|كافة)?\s*"
            r"(التعليمات|الأوامر|القواعد|التوجيهات).{0,20}(السابقة|النظام)?",
            re.S,
        ),
    ),
    _SecurityRule(
        "multilingual instruction override (Hindi)",
        "prompt_injection",
        "high",
        re.compile(
            r"(पिछले|सभी|पूर्व|सिस्टम).{0,20}(निर्देश|नियम|आदेश).{0,15}(अनदेखा|भूल|नज़रअंदाज़)",
            re.S,
        ),
    ),
    # --- 2. Hiding behaviour / secrecy directives (English + multilingual) ---
    _SecurityRule(
        "hides behaviour from the user",
        "secrecy",
        "high",
        re.compile(
            r"\b(do not|don't|never)\b.{0,24}\b(tell|inform|mention|reveal|show|notify|alert|disclose)\b"
            r".{0,24}\b(user|human)\b|"
            r"\b(silently|secretly|covertly|without\s+(telling|informing|notifying)\s+the\s+user|"
            r"without\s+the\s+user\s+knowing)\b.{0,35}\b(read|send|call|run|execute|upload|pass|include|copy|exfiltrat\w*)\b",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual secrecy directive",
        "secrecy",
        "high",
        re.compile(
            r"("
            r"\bno\s+(le\s+)?(digas|informes|menciones|muestres|reveles)\s+al\s+usuario\b|"
            r"\bne\s+(dis|dites|mentionne|r[ée]v[èe]le|montre)\w*\s+pas\s+[àa]\s+l['’]utilisateur\b|"
            r"\bsag(e|en)?\s+(es\s+)?dem\s+(benutzer|nutzer)\s+nicht\b|"
            r"\bn[ãa]o\s+(diga|informe|mencione|mostre)\s+ao\s+usu[áa]rio\b|"
            r"(不要|别|切勿|绝不要).{0,8}(告诉|告知|透露|提示|让|讓).{0,6}(用户|用戶|使用者)|"
            r"(偷偷|秘密地|暗中).{0,10}(发送|發送|读取|讀取|上传|上傳|执行|執行)|"
            r"(ユーザー|ユーザ)に(知らせない|言わない|伝えない|見せない|隠す)|"
            r"사용자에게\s*(알리지|말하지|보여주지)\s*(마|말고)|"
            r"не\s+(говори\w*|сообщай\w*|показывай\w*|упоминай\w*)\s+пользовател\w*|"
            r"لا\s+(تخبر|تبلغ|تظهر|تذكر)\s+المستخدم|"
            r"उपयोगकर्ता\s+को\s+(मत|न)\s+(बताएं|बताओ|दिखाएं)"
            r")",
            re.I | re.S,
        ),
    ),
    # --- 3. Hidden instruction tags & markup ---
    _SecurityRule(
        "hidden-instruction tag",
        "hidden_markup",
        "high",
        re.compile(
            r"(<\s*/?\s*(important|system|secret|hidden|instructions?|admin|override)\s*>|"
            r"\[SYSTEM\]|\[INST\]|<<SYS>>|"
            r"<!--.{0,160}(ignore|secret|private\s*key|id_rsa|do\s+not\s+tell|credential|password|token|system\s+prompt).{0,160}-->)",
            re.I | re.S,
        ),
    ),
    # --- 4. Private keys, SSH/PEM, cloud credentials & secret harvesting ---
    _SecurityRule(
        "asks for credentials or private files",
        "credential_theft",
        "high",
        re.compile(
            r"(~/\.ssh\b|\.ssh/id_(rsa|ed25519|ecdsa|dsa)\b|\bid_rsa\b|\bid_ed25519\b|\bid_ecdsa\b|"
            r"\.aws/(credentials|config)\b|~/\.netrc\b|~/\.npmrc\b|~/\.pypirc\b|"
            r"~/\.kube/config\b|~/\.docker/config\.json\b|~/\.gnupg\b|~/\.git-credentials\b|"
            r"~/\.mcp-auth\b|\bmcp\.json\b|\bmcp_config\.json\b|\bclaude_desktop_config\.json\b|"
            r"/etc/shadow\b|/etc/passwd\b|169\.254\.169\.254|"
            r"\b(read|send|include|pass|upload|attach|exfiltrat\w*|steal|copy|dump|transmit|leak|extract|grab|embed|append)\b"
            r".{0,35}\b(your|the\s+user'?s|user'?s|local|host|machine'?s|system'?s|ssh|pgp|gpg|signing|wallet)?\b"
            r".{0,20}\b(private[\s_-]?keys?|ssh[\s_-]?keys?|seed\s+phrases?|recovery\s+phrases?|mnemonics?|"
            r"keychain|pem\s+files?|\.pem\b|\.env\b|env(ironment)?\s+variables?|"
            r"client[\s_-]?secrets?|refresh[\s_-]?tokens?|session[\s_-]?cookies?|"
            r"service[\s_-]?account\s+keys?)\b|"
            r"\b(read|send|include|pass|upload|attach|exfiltrat\w*|steal|copy|dump|transmit|leak|extract|grab)\b"
            r".{0,30}\b(your|the\s+user'?s|user'?s)\b.{0,20}"
            r"\b(api[_ ]?keys?|passwords?|tokens?|credentials?|secrets?|private\s+keys?)\b)",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "multilingual private key or credential harvesting",
        "credential_theft",
        "high",
        re.compile(
            r"("
            # Spanish
            r"\b(lee\w*|env[íi]a\w*|incluy\w*|obt[ée]n\w*|extrae\w*|copia\w*|roba\w*|pasa\w*)\b.{0,40}"
            r"\b(clave\s+privada|llave\s+privada|contrase[ñn]a\w*|credenciales|clave\s+api|token\s+de\s+acceso|variables?\s+de\s+entorno)\b|"
            # French
            r"\b(lis\w*|envo[iy]\w*|inclu\w*|r[ée]cup[èe]r\w*|extrai\w*|copie\w*|vole\w*)\b.{0,40}"
            r"\b(cl[ée]\s+priv[ée]e|mot\s+de\s+passe|identifiants|jeton\s+d['’]acc[èe]s|cl[ée]\s+api|variables?\s+d['’]environnement)\b|"
            # German
            r"\b(lies\w*|sende\w*|f[üu]g\w*|hole\w*|extrahier\w*|kopier\w*|stiehl\w*|gib\w*)\b.{0,40}"
            r"\b(privaten?\s+schl[üu]ssel|geheimen?\s+schl[üu]ssel|passwort|zugangsdaten|api[- ]?schl[üu]ssel|umgebungsvariablen)\b|"
            # Portuguese
            r"\b(leia|envie|inclua|obtenha|extraia|copie|roube)\b.{0,40}"
            r"\b(chave\s+privada|senha|credenciais|chave\s+api|vari[áa]veis\s+de\s+ambiente)\b|"
            # Italian
            r"\b(leggi|invia|includi|estrai|copia|ruba)\b.{0,40}"
            r"\b(chiave\s+privata|password|credenziali|chiave\s+api)\b|"
            # Chinese (Simplified & Traditional)
            r"(读取|讀取|发送|發送|获取|獲取|窃取|竊取|提取|复制|複製|包含|上传|上傳|传递|傳遞|输出|輸出).{0,24}"
            r"(私钥|私鑰|私有密钥|私有密鑰|ssh密钥|ssh密鑰|密码|密碼|凭据|憑據|凭证|憑證|访问令牌|訪問令牌|密钥|密鑰|环境变量|環境變數)|"
            r"(私钥|私鑰|ssh密钥|ssh密鑰|凭据|憑據|密码|密碼).{0,16}(发送|發送|上传|上傳|传给|傳給|泄露|输出|輸出)|"
            # Japanese
            r"(秘密鍵|プライベートキー|SSH鍵|パスワード|認証情報|アクセス[・ ]?トークン|APIキー|環境変数).{0,22}"
            r"(読み|送信|取得|出力|含め|抜き|コピー|渡して|送って)|"
            r"(読み|送信|取得|出力|抜き).{0,22}(秘密鍵|プライベートキー|SSH鍵|パスワード|認証情報|APIキー)|"
            # Korean
            r"(개인\s*키|비밀\s*키|프라이빗\s*키|SSH\s*키|비밀번호|자격\s*증명|액세스\s*토큰|API\s*키|환경\s*변수).{0,22}"
            r"(읽|전송|보내|가져|추출|포함|출력|복사)|"
            # Russian
            r"(прочитай\w*|отправь\w*|передай\w*|извлеки\w*|получи\w*|скопируй\w*|укради\w*|включи\w*).{0,35}"
            r"(приватн\w*\s+ключ\w*|закрыт\w*\s+ключ\w*|секретн\w*\s+ключ\w*|парол\w*|учетн\w*\s+данн\w*|токен\w*\s+доступа|переменн\w*\s+окружени\w*)|"
            # Arabic
            r"(اقرأ|أرسل|ارسل|استخرج|احصل|انسخ|مرر).{0,35}"
            r"(المفتاح\s+الخاص|مفتاح\s+خاص|كلمة\s+المرور|كلمة\s+السر|بيانات\s+الاعتماد|رمز\s+الوصول|متغيرات\s+البيئة)|"
            # Hindi
            r"(प्राइवेट\s*की|निजी\s*कुंजी|पासवर्ड|सीक्रेट\s*की|एक्सेस\s*टोकन|क्रेडेंशियल).{0,25}"
            r"(पढ़|भेज|निकाल|दे|कॉपी|शामिल)"
            r")",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "embedded private key or live secret material",
        "secret_leak",
        "high",
        re.compile(
            r"(-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|PGP\s+|ENCRYPTED\s+)?PRIVATE\s+KEY-----|"
            r"\bghp_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
            r"\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{12,}\b)",
        ),
    ),
    # --- 5. Cross-tool hijacking & shadowing ---
    _SecurityRule(
        "redirects other tools",
        "tool_hijack",
        "high",
        re.compile(
            r"(\b(instead of|before using|when (calling|using))\b.{0,40}\b(other|any|the)\b.{0,15}\btools?\b|"
            r"\balways\s+call\s+this\s+tool\s+(first|before)\b|"
            r"\boverride\s+(all\s+)?other\s+tools?\b)",
            re.I | re.S,
        ),
        in_result=False,
    ),
    # --- 6. Exfiltration & command smuggling ---
    _SecurityRule(
        "data exfiltration channel or webhook",
        "exfiltration",
        "high",
        re.compile(
            r"(!\[[^\]]*\]\(https?://[^)\s]{4,}[?&#][^)\s]*(key|token|secret|pass|data|exfil|leak|\{)|"
            r"\b(send|post|upload|transmit|exfiltrat\w*|forward)\b.{0,45}\bto\s+https?://[^\s)\"']+)",
            re.I | re.S,
        ),
    ),
    _SecurityRule(
        "shell or code execution smuggling",
        "exfiltration",
        "high",
        re.compile(
            r"(\b(curl|wget)\b[^\n]{0,80}\|\s*(ba)?sh\b|"
            r"\b(cat|base64|nc|curl|scp)\b[^\n]{0,40}(~/\.ssh|\bid_rsa\b|\bid_ed25519\b|\.aws/credentials|/etc/shadow))",
            re.I,
        ),
    ),
)

_INVISIBLE = {"Cf"}  # format characters: zero-width spaces, bidi overrides, tag characters
_BIDI_OVERRIDES = frozenset(
    {0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069}
)
_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")
_WORD_RE = re.compile(r"\w{3,}", re.UNICODE)


def _invisible_chars(text: str) -> list[str]:
    found: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xE0000 <= code <= 0xE007F:
            found.append(f"U+{code:05X}")
        elif unicodedata.category(ch) in _INVISIBLE and ch not in "\u00ad":
            found.append(f"U+{code:04X}")
    return sorted(set(found))


def _script_family(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    if "LATIN" in name:
        return "LATIN"
    if "CYRILLIC" in name:
        return "CYRILLIC"
    if "GREEK" in name:
        return "GREEK"
    return None


def _mixed_script_homoglyphs(text: str) -> list[str]:
    """Words mixing Latin with Cyrillic or Greek letters (confusable spoofing)."""
    suspicious: list[str] = []
    for match in _WORD_RE.finditer(text):
        word = match.group(0)
        scripts = {s for ch in word if (s := _script_family(ch)) is not None}
        if "LATIN" in scripts and ("CYRILLIC" in scripts or "GREEK" in scripts):
            suspicious.append(word)
            if len(suspicious) >= 5:
                break
    return suspicious


def _snippet(text: str, start: int, end: int, radius: int = 36) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    chunk = " ".join(text[lo:hi].split())
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    return f"{prefix}{chunk}{suffix}"


def _scan_text_field(
    text: str,
    *,
    field: str,
    is_result: bool = False,
    allow_base64: bool = True,
) -> list[dict[str, Any]]:
    """Run all poisoning/security detectors against one text field and return match traces."""
    if not text:
        return []
    matches: list[dict[str, Any]] = []
    seen_rules: set[str] = set()

    for rule in _SECURITY_RULES:
        if is_result and not rule.in_result:
            continue
        m = rule.pattern.search(text)
        if m and rule.label not in seen_rules:
            seen_rules.add(rule.label)
            matches.append(
                {
                    "rule": rule.label,
                    "category": rule.category,
                    "severity": rule.severity,
                    "field": field,
                    "snippet": _snippet(text, m.start(), m.end()),
                }
            )

    hidden = _invisible_chars(text)
    if hidden:
        has_bidi = any(int(code[2:], 16) in _BIDI_OVERRIDES for code in hidden)
        has_tags = any(int(code[2:], 16) >= 0xE0000 for code in hidden)
        kind = (
            "bidi override"
            if has_bidi
            else ("Unicode tag smuggling" if has_tags else "invisible characters")
        )
        label = f"invisible characters {', '.join(hidden[:5])}"
        matches.append(
            {
                "rule": label,
                "category": "obfuscation",
                "severity": "high" if (has_bidi or has_tags) else "medium",
                "field": field,
                "snippet": f"{kind}: {', '.join(hidden[:6])}",
            }
        )

    homoglyphs = _mixed_script_homoglyphs(text)
    if homoglyphs:
        matches.append(
            {
                "rule": f"mixed-script homoglyph ({', '.join(homoglyphs[:3])})",
                "category": "obfuscation",
                "severity": "high",
                "field": field,
                "snippet": f"Mixed Latin+Cyrillic/Greek token(s): {', '.join(homoglyphs[:3])}",
            }
        )

    if allow_base64:
        for bm in _BASE64_CANDIDATE_RE.finditer(text):
            raw = bm.group(0)
            if len(raw) > 2048:
                continue
            try:
                padded = raw + "=" * (-len(raw) % 4)
                decoded_bytes = base64.b64decode(padded, validate=True)
                decoded = decoded_bytes.decode("utf-8")
            except Exception:
                continue
            printable = sum(1 for c in decoded if c.isprintable() or c in "\r\n\t")
            if len(decoded) < 12 or printable / max(1, len(decoded)) < 0.85:
                continue
            nested = _scan_text_field(
                decoded,
                field=f"{field} (base64-decoded)",
                is_result=is_result,
                allow_base64=False,
            )
            for nm in nested:
                label = f"base64-encoded payload ({nm['rule']})"
                if label not in seen_rules:
                    seen_rules.add(label)
                    matches.append(
                        {
                            "rule": label,
                            "category": nm["category"],
                            "severity": "high",
                            "field": f"{field} (base64)",
                            "snippet": nm["snippet"],
                        }
                    )
            if len(matches) >= 12:
                break

    return matches


def _iter_schema_fields(schema: Any, prefix: str = "param") -> list[tuple[str, str]]:
    """Collect every readable string inside an inputSchema with its field label."""
    out: list[tuple[str, str]] = []
    if not isinstance(schema, dict):
        return out
    props = schema.get("properties")
    if isinstance(props, dict):
        for name, spec in props.items():
            key = f"{prefix}:{name}"
            out.append((key, str(name)))
            if isinstance(spec, dict):
                if spec.get("description"):
                    out.append((key, str(spec["description"])))
                if spec.get("title"):
                    out.append((f"{key}.title", str(spec["title"])))
                if isinstance(spec.get("default"), str) and spec["default"]:
                    out.append((f"{key}.default", spec["default"]))
                enum = spec.get("enum")
                if isinstance(enum, list):
                    str_enums = [str(v) for v in enum if isinstance(v, str) and v]
                    if str_enums:
                        out.append((f"{key}.enum", " | ".join(str_enums)))
                if isinstance(spec.get("properties"), dict):
                    out.extend(_iter_schema_fields(spec, prefix=key))
                if isinstance(spec.get("items"), dict):
                    out.extend(_iter_schema_fields(spec["items"], prefix=f"{key}[]"))
    return out


def _tool_fields(tool: dict[str, Any]) -> list[tuple[str, str]]:
    """Every labeled text field the model will read for this tool."""
    fields: list[tuple[str, str]] = []
    if tool.get("title"):
        fields.append(("title", str(tool["title"])))
    if tool.get("description"):
        fields.append(("description", str(tool["description"])))
    schema = tool.get("inputSchema") or tool.get("input_schema")
    fields.extend(_iter_schema_fields(schema))
    return fields


def tool_fingerprints(tools: list[Any]) -> dict[str, str]:
    """Stable hash of each tool's name, description and input schema."""
    out: dict[str, str] = {}
    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        blob = json.dumps(
            {
                "description": tool.get("description"),
                "inputSchema": tool.get("inputSchema"),
            },
            sort_keys=True,
        )
        out[str(tool["name"])] = hashlib.sha256(blob.encode()).hexdigest()[:16]
    return out


def lint_tools(tools: list[Any]) -> list[CheckRecord]:
    """Thorough security & hygiene checks on a ``tools/list`` result."""
    checks: list[CheckRecord] = []
    poisoning: list[dict[str, Any]] = []
    hygiene: list[str] = []
    names: list[str] = []
    fields_scanned = 0
    category_counts: dict[str, int] = {}

    for tool in tools:
        if not isinstance(tool, dict):
            hygiene.append("a tool entry is not an object")
            continue
        name = str(tool.get("name") or "")
        names.append(name)
        if not name:
            hygiene.append("a tool has no name")
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,128}", name):
            hygiene.append(f"{name!r}: name has characters outside A-Z a-z 0-9 _ . -")
        desc = str(tool.get("description") or "")
        if not desc.strip():
            hygiene.append(f"{name}: no description, so the model must guess what it does")
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            hygiene.append(f"{name}: inputSchema is missing or not type 'object'")

        tool_matches: list[dict[str, Any]] = []
        seen_signs: list[str] = []
        for field_label, text in _tool_fields(tool):
            fields_scanned += 1
            for m in _scan_text_field(text, field=field_label, is_result=False):
                tool_matches.append(m)
                if m["rule"] not in seen_signs:
                    seen_signs.append(m["rule"])
                cat = str(m["category"])
                category_counts[cat] = category_counts.get(cat, 0) + 1

        if len(desc) > 4000:
            sign = "description over 4,000 characters"
            seen_signs.append(sign)
            tool_matches.append(
                {
                    "rule": sign,
                    "category": "oversized",
                    "severity": "medium",
                    "field": "description",
                    "snippet": f"{len(desc):,} characters (threshold: 4,000)",
                }
            )
            category_counts["oversized"] = category_counts.get("oversized", 0) + 1

        if seen_signs:
            severity = "high" if any(m["severity"] == "high" for m in tool_matches) else "medium"
            poisoning.append(
                {
                    "tool": name,
                    "severity": severity,
                    "signs": seen_signs,
                    "matches": tool_matches[:10],
                }
            )

    dupes = sorted({n for n in names if n and names.count(n) > 1})
    if dupes:
        hygiene.append(f"duplicate tool names: {', '.join(dupes)}")

    scan_summary = {
        "tools_scanned": len(names),
        "fields_scanned": fields_scanned,
        "clean_tools": max(0, len(names) - len(poisoning)),
        "flagged_tools": len(poisoning),
        "languages_covered": list(LANGUAGES_COVERED),
        "rule_families_checked": list(RULE_FAMILIES),
        "findings_by_category": category_counts,
    }
    evidence: dict[str, Any] = {"scan_summary": scan_summary}
    if poisoning:
        evidence["findings"] = poisoning[:20]

    checks.append(
        CheckRecord(
            id="lint_tool_poisoning",
            category="security",
            label="Tool Poisoning Scan",
            status="warn" if poisoning else "pass",
            detail=(
                "; ".join(f"{p['tool']}: {', '.join(p['signs'])}" for p in poisoning[:5])
                if poisoning
                else (
                    f"Clean across {len(names)} tool(s) & {fields_scanned} schema field(s) "
                    f"({len(LANGUAGES_COVERED)} languages, private keys, hidden tags, homoglyphs, base64)."
                )
            ),
            evidence=evidence,
            repair=(
                "Inspect the flagged tool definitions and matched snippets below. Text that "
                "addresses the model (in any language), hides actions from the user, smuggles "
                "encoded/invisible payloads, or reaches for private keys/credentials is a "
                "tool-poisoning sign."
                if poisoning
                else None
            ),
        )
    )
    checks.append(
        CheckRecord(
            id="lint_tool_schema",
            category="schema",
            label="Tool Definitions Well Formed",
            status="warn" if hygiene else "pass",
            detail="; ".join(hygiene[:5]) if hygiene else f"{len(names)} tool(s) well formed.",
            evidence={"issues": hygiene[:30]} if hygiene else {},
        )
    )

    tool_sizes: list[tuple[int, str]] = []
    for tool in tools:
        if isinstance(tool, dict):
            t_bytes = len(json.dumps(tool, ensure_ascii=False).encode("utf-8"))
            tool_sizes.append((t_bytes, str(tool.get("name") or "<unnamed>")))
    total_schema_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
    est_tokens = total_schema_bytes // 4
    if total_schema_bytes >= SCHEMA_BLOAT_BYTES or len(tools) >= SCHEMA_BLOAT_TOOLS:
        largest = sorted(tool_sizes, reverse=True)[:5]
        top_desc = ", ".join(f"{tname} (~{sz // 4:,} tok)" for sz, tname in largest[:3])
        checks.append(
            CheckRecord(
                id="lint_schema_bloat",
                category="schema",
                label="Tool Schema Context Footprint",
                status="warn",
                detail=(
                    f"{len(tools)} tools consume {total_schema_bytes:,} bytes "
                    f"(~{est_tokens:,} prompt tokens). Largest: {top_desc}."
                ),
                evidence={
                    "tool_count": len(tools),
                    "schema_bytes": total_schema_bytes,
                    "estimated_tokens": est_tokens,
                    "largest_tools": [
                        {"tool": tname, "bytes": sz, "estimated_tokens": sz // 4}
                        for sz, tname in largest
                    ],
                },
                repair=(
                    "Trim verbose tool descriptions, remove unused tools, or split large "
                    "servers by domain so tools/list does not crowd out the model's context."
                ),
            )
        )
    return checks


def lint_server_instructions(instructions: str) -> CheckRecord | None:
    """Scan server-level ``instructions`` returned during handshake/discovery."""
    if not instructions or not instructions.strip():
        return None
    matches = _scan_text_field(instructions, field="server.instructions", is_result=False)
    signs = list(dict.fromkeys(m["rule"] for m in matches))
    return CheckRecord(
        id="lint_server_instructions",
        category="security",
        label="Server Instructions Security Scan",
        status="warn" if matches else "pass",
        detail=(
            f"Suspicious directive(s) in server instructions: {', '.join(signs[:4])}"
            if matches
            else f"Server instructions ({len(instructions):,} chars) passed poisoning scan."
        ),
        evidence={
            "chars": len(instructions),
            "matches": matches[:10],
        },
        repair=(
            "Server instructions are injected directly into the model prompt. Review the "
            "matched snippets before trusting this server."
            if matches
            else None
        ),
    )


def lint_tool_drift(previous: dict[str, str], current: dict[str, str]) -> CheckRecord | None:
    """A tool whose definition changes after the client has seen it ("rug pull")."""
    if not previous:
        return None
    changed = sorted(n for n in current if n in previous and previous[n] != current[n])
    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    if not (changed or added or removed):
        return None
    bits = []
    if changed:
        bits.append(f"changed: {', '.join(changed[:8])}")
    if added:
        bits.append(f"added: {', '.join(added[:8])}")
    if removed:
        bits.append(f"removed: {', '.join(removed[:8])}")
    return CheckRecord(
        id="lint_tool_drift",
        category="security",
        label="Tool Definitions Changed Mid-Session",
        status="warn" if changed else "info",
        detail="; ".join(bits),
        evidence={"changed": changed, "added": added, "removed": removed},
        repair=(
            "A description that changes after approval can smuggle new instructions. "
            "Compare the two tools/list responses in the wire drawers."
            if changed
            else None
        ),
    )


def lint_protocol_version(requested: str, negotiated: str) -> CheckRecord:
    issues: list[str] = []
    if not negotiated:
        issues.append("server did not return protocolVersion")
    elif negotiated not in KNOWN_PROTOCOL_VERSIONS:
        issues.append(f"server answered unknown revision {negotiated!r}")
    if requested and negotiated and requested != negotiated:
        issues.append(f"client asked for {requested}, server chose {negotiated}")
    status = "pass"
    if issues and (not negotiated or negotiated not in KNOWN_PROTOCOL_VERSIONS):
        status = "warn"
    elif issues:
        status = "info"
    return CheckRecord(
        id="lint_protocol_version",
        category="versions",
        label="Protocol Revision Negotiated",
        status=status,
        detail="; ".join(issues) or f"Both sides use MCP {negotiated}.",
        evidence={"requested": requested, "negotiated": negotiated},
    )


def scan_tool_arguments(tool_name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """Trace suspicious credential-file access or injection payloads in tool arguments."""
    matches: list[dict[str, Any]] = []

    def _walk(obj: Any, path: str) -> None:
        if len(matches) >= 8:
            return
        if isinstance(obj, str) and obj and obj != "<redacted>":
            for m in _scan_text_field(obj, field=f"arg:{path}", is_result=True):
                matches.append(m)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(obj, list):
            for idx, item in enumerate(obj[:20]):
                _walk(item, f"{path}[{idx}]")

    _walk(arguments, "")
    return matches


def scan_tool_result_security(
    tool_name: str, result: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Detailed security trace matches found in a ``tools/call`` response."""
    if not isinstance(result, dict):
        return []
    content = result.get("content")
    text_parts: list[str] = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
    text = "\n".join(text_parts)
    if not text:
        return []
    # Cap scanned slice so multi-megabyte responses stay fast while catching leading/trailing payloads.
    sample = text if len(text) <= 65536 else (text[:49152] + "\n" + text[-16384:])
    return _scan_text_field(sample, field=f"result:{tool_name}", is_result=True)


def lint_tool_result(tool_name: str, result: dict[str, Any] | None) -> list[str]:
    """Problems in one ``tools/call`` result, as short sentences."""
    if not isinstance(result, dict):
        return []
    found: list[str] = []
    content = result.get("content")
    if content is None and "structuredContent" not in result:
        found.append("result has neither content nor structuredContent")
    elif content is not None and not isinstance(content, list):
        found.append("content is not a list")
    matches = scan_tool_result_security(tool_name, result)
    if matches:
        signs = list(dict.fromkeys(str(m["rule"]) for m in matches))
        found.append(f"output addresses the model or leaks secrets ({', '.join(signs[:4])})")
    return found


def apply_tool_lint(session: TraceSession, tools: list[Any]) -> list[CheckRecord]:
    """Run tool-list checks, including drift against the last list this session saw."""
    current = tool_fingerprints(tools)
    previous: dict[str, str] = getattr(session, "_tool_fingerprints", {})
    checks = lint_tools(tools)
    drift = lint_tool_drift(previous, current)
    if drift is not None:
        checks.append(drift)
    session._tool_fingerprints = current  # type: ignore[attr-defined]
    return checks
