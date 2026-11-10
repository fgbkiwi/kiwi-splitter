import os
import platform
import shutil
import sys
import re
import time
import json
import gc
import subprocess
import tempfile
import urllib.error
import urllib.request
from datetime import date
from typing import List, Dict, Any, Optional, Tuple, Callable

import pymupdf as fitz
import tiktoken

# Import explícito: o tiktoken descobre encodings via pkgutil em tiktoken_ext
# (namespace package). Empacotadores (Pynsist/Nuitka) não veem essa carga
# dinâmica e omitem openai_public.py → "Plugins found: []".
try:
    import tiktoken_ext.openai_public  # noqa: F401
except ImportError:
    pass

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QFileDialog, QProgressBar,
    QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView, QTextEdit,
    QMessageBox, QFrame, QScrollArea, QProgressDialog, QSizePolicy,
    QComboBox,
)
from PyQt6.QtCore import (
    Qt, QThread, QTimer, pyqtSignal, QRectF,
    QPropertyAnimation, QEasingCurve, QAbstractAnimation,
)
from PyQt6.QtGui import QIcon, QPixmap, QMovie, QPainter, QPainterPath

# Altura máxima padrão do Qt (remove travas de min/max após animação).
_QWIDGETSIZE_MAX = 16777215

APP_NAME = "Kiwi-Splitter"
APP_VERSION = "1.3.4"
GITHUB_OWNER = "fgbkiwi"
GITHUB_REPO = "kiwi-splitter"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
UPDATE_STATE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    APP_NAME,
)
UPDATE_CHECK_FILE = os.path.join(UPDATE_STATE_DIR, "update_check.json")
UI_PREFS_FILE = os.path.join(UPDATE_STATE_DIR, "ui_prefs.json")

def ts() -> str:
    return time.strftime("[%Y-%m-%d %H:%M:%S]")

def file_timestamp_suffix() -> str:
    """Sufixo de data/hora para nomes de arquivo: YYYYMMDD_HHMMSS."""
    return time.strftime("%Y%m%d_%H%M%S")

def parse_version(version: str) -> Tuple[int, ...]:
    cleaned = (version or "").strip().lstrip("vV")
    parts: List[int] = []
    for chunk in cleaned.split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts) if parts else (0,)

def version_is_newer(remote: str, local: str) -> bool:
    return parse_version(remote) > parse_version(local)

def load_update_check_state() -> Dict[str, Any]:
    try:
        if os.path.exists(UPDATE_CHECK_FILE):
            with open(UPDATE_CHECK_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}

def save_update_check_state(state: Dict[str, Any]) -> None:
    try:
        os.makedirs(UPDATE_STATE_DIR, exist_ok=True)
        with open(UPDATE_CHECK_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass

def should_check_for_updates_today() -> bool:
    state = load_update_check_state()
    return state.get("last_check_date") != date.today().isoformat()

def mark_update_checked() -> None:
    state = load_update_check_state()
    state["last_check_date"] = date.today().isoformat()
    save_update_check_state(state)

def load_ui_prefs() -> Dict[str, Any]:
    try:
        if os.path.exists(UI_PREFS_FILE):
            with open(UI_PREFS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}

def save_ui_prefs(prefs: Dict[str, Any]) -> None:
    try:
        os.makedirs(UPDATE_STATE_DIR, exist_ok=True)
        current = load_ui_prefs()
        current.update(prefs)
        with open(UI_PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
    except Exception:
        pass

def _existing_dir(path: Optional[str]) -> str:
    if path and os.path.isdir(path):
        return path
    return ""

def _installer_suffixes() -> Tuple[str, ...]:
    """Extensão do instalador desta plataforma (o .exe do Windows não serve no Linux)."""
    if sys.platform.startswith("linux"):
        return (".deb",)
    if sys.platform == "darwin":
        return (".dmg", ".pkg")
    return (".exe",)


def _installer_extension() -> str:
    return _installer_suffixes()[0]


def _preferred_arch_tokens() -> Tuple[str, ...]:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return ("amd64", "x86_64")
    if machine in ("aarch64", "arm64"):
        return ("arm64", "aarch64")
    return (machine,) if machine else ()


def pick_installer_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    suffixes = _installer_suffixes()
    named: List[Dict[str, Any]] = []
    fallback: List[Dict[str, Any]] = []
    for asset in assets or []:
        name = str(asset.get("name") or "")
        url = asset.get("browser_download_url")
        if not url:
            continue
        lower = name.lower()
        if not lower.endswith(suffixes):
            continue
        if "kiwi-splitter" in lower or "kiwi_splitter" in lower:
            named.append(asset)
        else:
            fallback.append(asset)
    candidates = named or fallback
    if not candidates:
        return None

    arch_tokens = _preferred_arch_tokens()
    other_arch = ("amd64", "arm64", "aarch64", "x86_64", "i386")

    def _rank(asset: Dict[str, Any]) -> Tuple[int, int, str]:
        name = str(asset.get("name") or "")
        lower = name.lower()
        if arch_tokens and any(token in lower for token in arch_tokens):
            arch_rank = 0
        elif any(token in lower for token in other_arch):
            arch_rank = 2
        else:
            arch_rank = 1
        generic_rank = 0 if ("setup" in lower or "_" in lower) else 1
        return (arch_rank, generic_rank, name)

    candidates.sort(key=_rank)
    return candidates[0]


_USER_SHADOW_DESKTOP = "kiwi-splitter.desktop"
_USER_SHADOW_MARKERS = (
    "/.local/bin/kiwi-splitter",
    "/.local/opt/kiwi-splitter",
)


class DebInstallCancelled(Exception):
    """O usuário recusou a senha de administrador ou fechou o diálogo do sistema."""


def installer_download_dir() -> str:
    """Pasta gravável onde o instalador baixado fica até ser executado."""
    if sys.platform.startswith("linux"):
        cache_root = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache"
        )
        path = os.path.join(cache_root, "kiwi-splitter", "updates")
    else:
        path = os.path.join(tempfile.gettempdir(), "kiwi-splitter-updates")
    os.makedirs(path, exist_ok=True)
    return path


def _user_desktop_path(home: str) -> str:
    return os.path.join(home, ".local", "share", "applications", _USER_SHADOW_DESKTOP)


def _desktop_file_shadows_system_package(desktop_path: str) -> bool:
    try:
        with open(desktop_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return False
    return any(marker in text for marker in _USER_SHADOW_MARKERS)


def user_local_install_shadows_system(home: Optional[str] = None) -> bool:
    """True quando o atalho em ~/.local aponta para a cópia antiga, e não para /usr/bin."""
    home_path = os.path.abspath(home or os.path.expanduser("~"))
    return _desktop_file_shadows_system_package(_user_desktop_path(home_path))


def retire_user_local_install(home: Optional[str] = None) -> bool:
    """Remove a cópia em ~/.local que o menu prefere ao pacote do sistema.

    Um arquivo com o mesmo nome em ``~/.local/share/applications`` esconde
    ``/usr/share/applications``. Se ele ainda aponta para ``~/.local/opt``,
    o menu continua abrindo a versão anterior depois do ``apt install``.
    """
    home_path = os.path.abspath(home or os.path.expanduser("~"))
    desktop = _user_desktop_path(home_path)
    if not _desktop_file_shadows_system_package(desktop):
        return False

    try:
        os.remove(desktop)
    except OSError:
        pass

    launcher = os.path.join(home_path, ".local", "bin", "kiwi-splitter")
    try:
        with open(launcher, "r", encoding="utf-8", errors="replace") as handle:
            launcher_text = handle.read()
        if "/.local/opt/kiwi-splitter" in launcher_text:
            os.remove(launcher)
    except OSError:
        pass

    opt_dir = os.path.join(home_path, ".local", "opt", "kiwi-splitter")
    if os.path.isfile(os.path.join(opt_dir, "kiwi_splitter.py")):
        shutil.rmtree(opt_dir, ignore_errors=True)

    icons_root = os.path.join(home_path, ".local", "share", "icons")
    if os.path.isdir(icons_root):
        for dirpath, _dirnames, _filenames in os.walk(icons_root):
            if os.path.basename(dirpath) != "apps":
                continue
            icon = os.path.join(dirpath, "kiwi-splitter.png")
            if os.path.isfile(icon):
                try:
                    os.remove(icon)
                except OSError:
                    pass

    applications_dir = os.path.join(home_path, ".local", "share", "applications")
    update_db = shutil.which("update-desktop-database")
    if update_db and os.path.isdir(applications_dir):
        subprocess.run([update_db, "-q", applications_dir], check=False)
    icon_cache = shutil.which("gtk-update-icon-cache")
    hicolor = os.path.join(icons_root, "hicolor")
    if icon_cache and os.path.isdir(hicolor):
        subprocess.run(
            [icon_cache, "-f", "-t", hicolor],
            check=False,
            capture_output=True,
        )
    return True


def install_deb_package(installer_path: str) -> None:
    """Instala o .deb com apt.

    No Pop!_OS, ``xdg-open`` de um ``.deb`` abre a Loja COSMIC (ou o
    compactador de arquivos). Nenhum dos dois substitui o pacote que o
    menu de aplicativos executa.
    """
    path = os.path.abspath(installer_path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass

    apt = shutil.which("apt-get")
    pkexec = shutil.which("pkexec")
    if not apt or not pkexec:
        raise RuntimeError(
            "Não encontrei apt-get e pkexec para instalar o pacote.\n"
            f"Instale manualmente com:\nsudo apt install {path}"
        )

    proc = subprocess.run(
        [pkexec, apt, "install", "-y", path],
        capture_output=True,
        text=True,
    )
    if proc.returncode in (126, 127):
        raise DebInstallCancelled()
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 1200:
            detail = detail[-1200:]
        raise RuntimeError(
            detail or f"A instalação terminou com código {proc.returncode}."
        )


def launch_downloaded_installer(installer_path: str) -> None:
    """Abre o instalador do Windows. No Linux a instalação é install_deb_package."""
    subprocess.Popen([installer_path], shell=False)

def normalize_desc(s: str) -> str:
    if not s: return ""
    s = s.replace("\u00A0", " ")
    s = re.sub(r"[\u2000-\u200B]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

# Perfis de tokenização. O fallback antigo chars/4 subestima ~2x texto jurídico em PT
# (OpenAI ~2,0–2,1 chars/token; Gemini no texto PDF ~1,6; no Markdown OCR ~3,1–3,3).
TOKEN_PROVIDER_OPENAI = "openai"
TOKEN_PROVIDER_GEMINI = "gemini"
TOKEN_PROVIDER_LABELS = {
    TOKEN_PROVIDER_OPENAI: "OpenAI (tiktoken cl100k)",
    TOKEN_PROVIDER_GEMINI: "Google Gemini / AI Studio",
}
DEFAULT_TOKEN_PROVIDER = TOKEN_PROVIDER_GEMINI

# Margem observada: AI Studio contou ~5–6% a mais que o tokenizer local Gemma3 no mesmo .md
AI_STUDIO_UPLOAD_MARGIN = 1.06

_GEMMA3_MODEL_URL = (
    "https://raw.githubusercontent.com/google/gemma_pytorch/"
    "014acb7ac4563a5f77c76d7ff98f31b568c16508/tokenizer/"
    "gemma3_cleaned_262144_v2.spiece.model"
)
_GEMMA3_MODEL_SHA256 = (
    "1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c"
)

_tiktoken_enc = None  # Encoding | False (falha permanente) | None (ainda não tentou)
_tiktoken_error: Optional[str] = None
_gemini_sp = None
_token_method: Dict[str, str] = {}


def _heuristic_tokens(text: str, provider: str) -> int:
    """Fallback calibrado para português jurídico (nunca usar chars/4 genérico)."""
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return 0
    words = len(re.findall(r"\S+", clean))
    chars = len(clean)
    if provider == TOKEN_PROVIDER_GEMINI:
        # Conservador para limite de contexto: tende a sobrestimar em Markdown OCR.
        return max(int(chars / 1.7), int(words * 1.8))
    return max(int(chars / 2.05), int(words * 1.5))


def _register_tiktoken_plugins_manually() -> None:
    """Registra construtores se a descoberta via pkgutil falhar no app empacotado."""
    from tiktoken_ext.openai_public import ENCODING_CONSTRUCTORS
    import tiktoken.registry as reg

    with reg._lock:
        if reg.ENCODING_CONSTRUCTORS is None:
            reg.ENCODING_CONSTRUCTORS = {}
        for name, constructor in ENCODING_CONSTRUCTORS.items():
            reg.ENCODING_CONSTRUCTORS.setdefault(name, constructor)
        # Invalidar cache de plugins vazios gerado antes do registro.
        reg._available_plugin_modules.cache_clear()


def _get_tiktoken_encoder():
    global _tiktoken_enc, _tiktoken_error
    if _tiktoken_enc is False:
        raise RuntimeError(_tiktoken_error or "tiktoken indisponível")
    if _tiktoken_enc is not None:
        return _tiktoken_enc
    try:
        try:
            _tiktoken_enc = tiktoken.get_encoding("cl100k_base")
        except ValueError:
            # Plugins found: [] — típico de instalador sem tiktoken_ext descoberto.
            _register_tiktoken_plugins_manually()
            _tiktoken_enc = tiktoken.get_encoding("cl100k_base")
        return _tiktoken_enc
    except Exception as e:
        _tiktoken_enc = False
        _tiktoken_error = str(e)
        raise


def _gemma3_model_path() -> str:
    cache_dir = os.path.join(UPDATE_STATE_DIR, "tokenizers")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "gemma3_cleaned_262144_v2.spiece.model")


def _ensure_gemma3_model(log_cb: Optional[Callable[[str], None]] = None) -> str:
    import hashlib

    path = _gemma3_model_path()
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return path
    if log_cb:
        log_cb("Baixando tokenizer Gemma3 (Gemini/AI Studio) para contagem local de tokens...")
    req = urllib.request.Request(
        _GEMMA3_MODEL_URL,
        headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != _GEMMA3_MODEL_SHA256:
        raise RuntimeError(
            f"Hash do tokenizer Gemma3 inválido (obtido {digest[:12]}…)."
        )
    tmp_path = path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(data)
    os.replace(tmp_path, path)
    if log_cb:
        log_cb(f"Tokenizer Gemma3 salvo em cache ({len(data) / (1024 * 1024):.1f} MB).")
    return path


def _get_gemini_sentencepiece(log_cb: Optional[Callable[[str], None]] = None):
    global _gemini_sp
    if _gemini_sp is not None:
        return _gemini_sp
    import sentencepiece as spm

    path = _ensure_gemma3_model(log_cb=log_cb)
    processor = spm.SentencePieceProcessor()
    if not processor.Load(path):
        raise RuntimeError("Falha ao carregar SentencePiece Gemma3.")
    _gemini_sp = processor
    return _gemini_sp


def estimate_tokens(
    text: str,
    provider: str = DEFAULT_TOKEN_PROVIDER,
    log_cb: Optional[Callable[[str], None]] = None,
) -> int:
    """Conta tokens com o tokenizer do provedor-alvo (ou fallback calibrado)."""
    if not text:
        return 0
    provider = provider if provider in TOKEN_PROVIDER_LABELS else DEFAULT_TOKEN_PROVIDER

    if provider == TOKEN_PROVIDER_OPENAI:
        try:
            enc = _get_tiktoken_encoder()
            # disallowed_special=() evita falha em textos com sequências especiais.
            n = len(enc.encode(text, disallowed_special=()))
            _token_method[provider] = "tiktoken:cl100k_base"
            return n
        except Exception as e:
            # Aviso uma única vez: a falha fica cacheada em _tiktoken_enc=False.
            if log_cb and _token_method.get(provider) != "heuristic:openai-pt":
                log_cb(f"Aviso: tiktoken indisponível ({e}); usando heurística PT-BR.")
            _token_method[provider] = "heuristic:openai-pt"
            return _heuristic_tokens(text, TOKEN_PROVIDER_OPENAI)

    try:
        sp = _get_gemini_sentencepiece(log_cb=log_cb)
        n = len(sp.EncodeAsIds(text))
        _token_method[provider] = "sentencepiece:gemma3"
        # AI Studio costuma reportar um pouco acima do tokenizer local no mesmo texto.
        return int(round(n * AI_STUDIO_UPLOAD_MARGIN))
    except Exception as e:
        if log_cb:
            log_cb(f"Aviso: tokenizer Gemini indisponível ({e}); usando heurística PT-BR.")
        _token_method[provider] = "heuristic:gemini-pt"
        return _heuristic_tokens(text, TOKEN_PROVIDER_GEMINI)


def estimate_tokens_both(
    text: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, int]:
    return {
        TOKEN_PROVIDER_OPENAI: estimate_tokens(text, TOKEN_PROVIDER_OPENAI, log_cb=log_cb),
        TOKEN_PROVIDER_GEMINI: estimate_tokens(text, TOKEN_PROVIDER_GEMINI, log_cb=log_cb),
    }


def estimate_pdf_subset_bytes(
    src_doc: fitz.Document,
    start_page: int,
    end_page: int,
) -> int:
    """Estima o tamanho em bytes de um subconjunto de páginas (PDF sanitizado)."""
    if end_page < start_page:
        end_page = start_page
    subset = fitz.open()
    try:
        subset.insert_pdf(src_doc, from_page=start_page, to_page=end_page)
        return len(subset.tobytes(garbage=3, deflate=True))
    finally:
        subset.close()


def format_bytes(n: int) -> str:
    """Formata bytes para exibição compacta (B / KB / MB)."""
    n = max(0, int(n or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"

def resource_path(filename: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)

def pixmap_with_rounded_corners(pixmap: QPixmap, radius: int = 28) -> QPixmap:
    """Retorna o pixmap com cantos arredondados (áreas externas transparentes)."""
    if pixmap.isNull() or radius <= 0:
        return pixmap
    rounded = QPixmap(pixmap.size())
    rounded.fill(Qt.GlobalColor.transparent)
    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, pixmap.width(), pixmap.height()), float(radius), float(radius))
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return rounded

class AppState:
    def __init__(self):
        self.pdf_path: str = ""
        self.output_dir: str = ""
        self.last_pdf_dir: str = ""
        self.documents: List[Dict[str, Any]] = []
        self.log_lines: List[str] = []
        self.selections_cache: Dict[str, Dict[str, bool]] = {}
        self.token_provider: str = DEFAULT_TOKEN_PROVIDER
        self.load_selections()
        self.load_ui_prefs()

    def load_ui_prefs(self):
        prefs = load_ui_prefs()
        self.last_pdf_dir = _existing_dir(prefs.get("last_pdf_dir"))
        self.output_dir = _existing_dir(prefs.get("last_output_dir"))

    def remember_pdf_location(self, pdf_path: str) -> None:
        pdf_dir = _existing_dir(os.path.dirname(pdf_path))
        if not pdf_dir:
            return
        self.last_pdf_dir = pdf_dir
        save_ui_prefs({"last_pdf_dir": pdf_dir})

    def remember_output_dir(self, output_dir: str) -> None:
        output_dir = _existing_dir(output_dir)
        if not output_dir:
            return
        self.output_dir = output_dir
        save_ui_prefs({"last_output_dir": output_dir})
        
    def load_selections(self):
        try:
            if os.path.exists("selections_kiwi_splitter.json"):
                with open("selections_kiwi_splitter.json", "r", encoding="utf-8") as f:
                    self.selections_cache = json.load(f)
        except Exception:
            self.selections_cache = {}

    def save_selections(self):
        try:
            data = {}
            if os.path.exists("selections_kiwi_splitter.json"):
                with open("selections_kiwi_splitter.json", "r", encoding="utf-8") as f:
                    data = json.load(f)
            data.update(self.selections_cache)
            with open("selections_kiwi_splitter.json", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

class SumarioParser:
    def __init__(self, pdf_path: str, logger_signal=None):
        self.pdf_path = pdf_path
        self.id_regex = re.compile(r'(?:ID\.?|Id\.?|Num\.?|Doc\.?)\s*([a-f0-9]{7})\b|(?:-\s+)([a-f0-9]{7})\s*$', re.IGNORECASE | re.MULTILINE)
        self.events: List[str] = []
        self._page_text_cache = {}
        self.logger_signal = logger_signal

    def _log(self, msg):
        self.events.append(f"{ts()} {msg}")
        if self.logger_signal:
            self.logger_signal.emit(msg)

    def parse(self) -> List[Dict[str, Any]]:
        self._log("Sumário: tentando PyMuPDF nas últimas páginas.")
        docs = self._parse_with_pymupdf()
        final = self._finalize_ranges(docs)
        self._log(f"Sumário: peças identificadas={len(final)}.")
        return final

    def _find_sumario_start_page(self, doc) -> Optional[int]:
        """Localiza a 1ª página do índice PJe-JT pelo cabeçalho SUMÁRIO (não por tabelas)."""
        # Processos longos podem ter sumário extenso; busca nas últimas 120 páginas.
        # Há sumários aninhados quando se junta carta precatória (ou outro processo):
        # o índice oficial do PDF baixado fica sempre no FINAL — usar a última ocorrência.
        start_search = max(0, len(doc) - 120)
        found: Optional[int] = None
        heading_re = re.compile(r"\bSUM[AÁ]RIO\b", re.IGNORECASE)
        for i in range(start_search, len(doc)):
            raw = doc[i].get_text("text") or ""
            head = normalize_desc(raw[:500]).upper()
            if not heading_re.search(head):
                continue
            # Exige SUMÁRIO no início da página ou acompanhado de "Documentos" (tabela do PJe).
            if heading_re.match(head) or (
                "DOCUMENTO" in head and ("ID" in head or "ID." in head)
            ):
                found = i  # última ocorrência vence
        return found

    def _parse_with_pymupdf(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        self._sumario_start_page: Optional[int] = None
        with fitz.open(self.pdf_path) as doc:
            self._sumario_start_page = self._find_sumario_start_page(doc)
            if self._sumario_start_page is not None:
                self._log(
                    f"Sumário: cabeçalho encontrado na página {self._sumario_start_page + 1}."
                )
                # Índice oficial: só as páginas do sumário (evita protocolo/anexos no fim).
                page_range = range(self._sumario_start_page, len(doc))
            else:
                self._log("Sumário: cabeçalho não encontrado; fallback nas últimas 20 páginas.")
                page_range = range(max(0, len(doc) - 20), len(doc))

            for i in page_range:
                page = doc[i]
                links = []
                try:
                    links = page.get_links()
                except Exception:
                    links = []
                tf = None
                try:
                    tf = page.find_tables()
                except Exception:
                    tf = None
                if not tf or not getattr(tf, "tables", None):
                    continue
                for tab in tf.tables:
                    header_names = [str(n).strip().lower() for n in (tab.header.names if getattr(tab, "header", None) else [])]
                    data_rows: List[List[str]] = []
                    try:
                        extract_fn = getattr(tab, "extract", None)
                        if callable(extract_fn):
                            data_rows = extract_fn()
                        else:
                            data_rows = []
                    except Exception:
                        data_rows = []
                    if not data_rows:
                        continue
                        
                    header_row_idx = -1
                    for idx, row in enumerate(data_rows[:5]):
                        row_join = " ".join([str(x) for x in row if x is not None]).lower()
                        if "documento" in row_join and ("id" in row_join or "id." in row_join):
                            header_row_idx = idx
                            break
                    id_idx = -1
                    doc_idx = -1
                    type_idx = -1
                    if header_row_idx != -1:
                        hdr_cells = data_rows[header_row_idx]
                        for idx, name in enumerate(hdr_cells):
                            nm = str(name or "").replace(":", "").strip().lower()
                            if id_idx == -1 and nm.startswith("id"): id_idx = idx
                            if doc_idx == -1 and "documento" in nm: doc_idx = idx
                            if type_idx == -1 and "tipo" in nm: type_idx = idx
                    elif header_names:
                        normalized = [str(n or "").replace(":", "").strip().lower() for n in header_names]
                        valid_exact = any(h in normalized for h in ["id", "id.", "documento", "tipo"])
                        has_idlike = any(re.fullmatch(r'[a-f0-9]{7}', s) for s in normalized)
                        has_datelike = any(re.search(r'\d{2}/\d{2}/\d{4}', s) for s in normalized)
                        if valid_exact and not has_idlike and not has_datelike:
                            for idx, name in enumerate(normalized):
                                if id_idx == -1 and name in ["id", "id."]: id_idx = idx
                                if doc_idx == -1 and name == "documento": doc_idx = idx
                                if type_idx == -1 and name == "tipo": type_idx = idx
                    else:
                        if data_rows and len(data_rows[0]) >= 4:
                            first_row = [str(x or "") for x in data_rows[0]]
                            if re.search(r'^[a-f0-9]{7}$', first_row[0], re.IGNORECASE):
                                id_idx, doc_idx, type_idx = 0, 2, 3

                    if id_idx == -1 or doc_idx == -1:
                        id_idx = 0 if id_idx == -1 else id_idx
                        doc_idx = 2 if doc_idx == -1 else doc_idx
                        type_idx = 3 if type_idx == -1 else type_idx
                        
                    row_objs = getattr(tab, "rows", [])
                    rows_offset = header_row_idx + 1 if header_row_idx != -1 else 0
                    
                    for r in range(rows_offset, len(data_rows)):
                        row = data_rows[r]
                        raw_id = (str(row[id_idx]).strip() if len(row) > id_idx and row[id_idx] is not None else "")
                        raw_doc = (str(row[doc_idx]).strip() if len(row) > doc_idx and row[doc_idx] is not None else "")
                        raw_type = (str(row[type_idx]).strip() if len(row) > type_idx and row[type_idx] is not None else "")
                        
                        m_id = re.search(r'([a-f0-9]{7})', raw_id, re.IGNORECASE)
                        doc_id = (m_id.group(1) if m_id else None)
                        if not doc_id:
                            m2 = re.search(r'([a-f0-9]{7})', raw_doc, re.IGNORECASE)
                            doc_id = (m2.group(1) if m2 else None)
                        if not doc_id:
                            continue
                        doc_id = doc_id.lower()
                        doc_desc = normalize_desc(raw_doc or "")
                        doc_type = normalize_desc(raw_type or "")
                        if (not doc_desc or (doc_type and doc_desc.lower() == doc_type.lower())) and len(row) >= 4:
                            raw_doc2 = str(row[-2] or "").strip()
                            raw_type2 = str(row[-1] or "").strip()
                            if raw_doc2: doc_desc = normalize_desc(raw_doc2)
                            if raw_type2: doc_type = normalize_desc(raw_type2)
                            
                        dest_page = -1
                        try:
                            tbl_row_idx = r if header_row_idx != -1 else r
                            if 0 <= tbl_row_idx < len(row_objs):
                                cells = getattr(row_objs[tbl_row_idx], "cells", [])
                                doc_cell_rect = None
                                if 0 <= doc_idx < len(cells):
                                    try: doc_cell_rect = fitz.Rect(cells[doc_idx])
                                    except Exception: doc_cell_rect = None
                                    for link in links:
                                        if link.get("kind") == 1:
                                            lrect = fitz.Rect(link["from"])
                                            if doc_cell_rect and lrect.intersects(doc_cell_rect):
                                                dest_page = int(link["page"])
                                                break
                        except Exception:
                            dest_page = -1

                        # Destino dentro do próprio sumário é inválido (ID só aparece no índice).
                        sumario_start = self._sumario_start_page
                        if dest_page != -1 and sumario_start is not None and dest_page >= sumario_start:
                            dest_page = -1
                            
                        if dest_page == -1:
                            search_end = sumario_start if sumario_start is not None else len(doc)
                            for pnum in range(0, search_end):
                                if pnum not in self._page_text_cache:
                                    self._page_text_cache[pnum] = doc[pnum].get_text("text")
                                pg_txt = self._page_text_cache[pnum].lower()
                                if doc_id in pg_txt:
                                    dest_page = pnum
                                    break
                                    
                        if dest_page != -1:
                            out.append({
                                "id": doc_id,
                                "start_page": dest_page,
                                "type": (doc_type or "Desconhecido"),
                                "display_name": f"{doc_desc} (ID: {doc_id})",
                                "description": doc_desc,
                                "token_est": 0,
                                "bytes_est": 0,
                            })
                            
        unique: Dict[str, Dict[str, Any]] = {}
        for d in out:
            if d["id"] not in unique:
                unique[d["id"]] = d
        final = list(unique.values())
        final.sort(key=lambda x: x["start_page"])
        return final

    def _finalize_ranges(self, docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not docs:
            return docs
        with fitz.open(self.pdf_path) as doc:
            total_pages = len(doc)
            sumario_start = getattr(self, "_sumario_start_page", None)

            # Páginas do sumário PJe-JT (final do PDF) viram peça própria (desselecionável com aviso).
            sumario_item = {
                "id": "sumario",
                "start_page": sumario_start if sumario_start is not None else 0,
                "end_page": total_pages - 1,
                "type": "SUMÁRIO",
                "display_name": "Sumário do Processo (PJe-JT)",
                "description": "Sumário do Processo (PJe-JT)",
                "token_est": 0,
                "bytes_est": 0,
                "selected": True,
                "warn_on_unselect": True,
            }
            if sumario_start is not None and 0 <= sumario_start < total_pages:
                docs = [d for d in docs if d.get("start_page", -1) < sumario_start]
                if docs:
                    docs.sort(key=lambda x: x["start_page"])
                    for i in range(len(docs) - 1):
                        docs[i]["end_page"] = docs[i + 1]["start_page"] - 1
                    last_end = sumario_start - 1
                    if last_end < docs[-1]["start_page"]:
                        last_end = docs[-1]["start_page"]
                    docs[-1]["end_page"] = last_end
                sumario_item["start_page"] = sumario_start
                docs.append(sumario_item)
                self._log(
                    f"Sumário: páginas {sumario_start + 1}–{total_pages} "
                    "incluídas como item selecionável (aviso ao desmarcar)."
                )
            else:
                docs.sort(key=lambda x: x["start_page"])
                for i in range(len(docs) - 1):
                    docs[i]["end_page"] = docs[i + 1]["start_page"] - 1
                docs[-1]["end_page"] = total_pages - 1

            if docs and docs[0].get("id") != "sumario" and docs[0]["start_page"] > 0:
                capa_end = docs[0]["start_page"] - 1
                if capa_end >= 0:
                    capa_doc = {
                        "id": "capa",
                        "start_page": 0, "end_page": capa_end,
                        "type": "CAPA",
                        "display_name": "Capa / Termos Iniciais",
                        "description": "Capa / Termos Iniciais",
                        "token_est": 0,
                        "bytes_est": 0,
                        "selected": True
                    }
                    docs.insert(0, capa_doc)
            
            for d in docs:
                try:
                    sp = int(d.get("start_page", 0))
                    ep = int(d.get("end_page", sp))
                    if ep < sp: ep = sp; d["end_page"] = sp
                    combined_text = []
                    for p in range(sp, ep + 1):
                        if p not in self._page_text_cache:
                            self._page_text_cache[p] = doc[p].get_text("text")
                        combined_text.append(self._page_text_cache[p])
                    text = "\n".join(combined_text)
                    both = estimate_tokens_both(text, log_cb=self._log)
                    d["token_est_openai"] = both[TOKEN_PROVIDER_OPENAI]
                    d["token_est_gemini"] = both[TOKEN_PROVIDER_GEMINI]
                    d["token_est"] = both[DEFAULT_TOKEN_PROVIDER]
                    d["text_chars"] = len(text)
                    d["bytes_est"] = estimate_pdf_subset_bytes(doc, sp, ep)
                except Exception:
                    d.setdefault("token_est_openai", 0)
                    d.setdefault("token_est_gemini", 0)
                    d.setdefault("token_est", 0)
                    d.setdefault("bytes_est", 0)
        methods = ", ".join(f"{k}={v}" for k, v in sorted(_token_method.items()))
        if methods:
            self._log(f"Método de contagem de tokens: {methods}")
        self._log(
            "Estimativa de tokens baseada no texto embutido do PDF (não inclui OCR de imagens). "
            "Markdown OCR pode divergir."
        )
        self._log(
            "Estimativa de bytes = tamanho aproximado do subconjunto PDF sanitizado "
            "(deflate); o arquivo consolidado final pode ser um pouco menor por "
            "compartilhar fontes/recursos entre páginas."
        )
        return docs

def split_pdf_files(pdf_path: str, output_dir: str, selected_pages: List[int], max_mb: int, log_cb):
    max_bytes = max_mb * 1024 * 1024
    base_name = os.path.basename(pdf_path).replace(".pdf", "")
    run_suffix = file_timestamp_suffix()
    
    full_sanitized_name = f"{base_name}_full_sanitized_{run_suffix}.pdf"
    full_sanitized_path = os.path.join(output_dir, full_sanitized_name)
    
    log_cb(f"Gerando arquivo consolidado sanitizado...")
    doc_full = fitz.open(pdf_path)
    doc_full.select(selected_pages)
    doc_full.save(full_sanitized_path, garbage=4, deflate=True)
    full_size = os.path.getsize(full_sanitized_path)
    doc_full.close()
    
    if full_size <= max_bytes:
        log_cb(f"  Salvo arquivo unico: {full_sanitized_name} ({full_size / (1024*1024):.2f} MB)")
        log_cb("O arquivo consolidado cabe no limite estabelecido. Fracionamento ignorado.")
        log_cb("Processo finalizado com sucesso!")
        return
        
    log_cb(f"  Salvo arquivo unico: {full_sanitized_name} ({full_size / (1024*1024):.2f} MB)")
    log_cb(f"O arquivo excede o limite de {max_mb}MB. Iniciando particionamento adicional...")
    
    part_number = 1
    remaining_pages = selected_pages[:]
    
    while remaining_pages:
        chunk_to_test = remaining_pages[:1000]
        doc = fitz.open(pdf_path)
        doc.select(chunk_to_test)
        total_size = len(doc.tobytes(garbage=3))
        doc.close()
        
        if total_size <= max_bytes:
            doc = fitz.open(pdf_path)
            doc.select(chunk_to_test)
            out_name = f"{base_name}_part{part_number}_{run_suffix}.pdf"
            out_path = os.path.join(output_dir, out_name)
            doc.save(out_path, garbage=4, deflate=True)
            final_size = os.path.getsize(out_path)
            doc.close()
            log_cb(f"  Salva particao: {out_name} ({final_size / (1024*1024):.2f} MB, {len(chunk_to_test)} págs)")
            
            remaining_pages = remaining_pages[len(chunk_to_test):]
            part_number += 1
            continue
            
        low = 1
        high = len(chunk_to_test) - 1
        best_split = 1
        
        while low <= high:
            mid = (low + high) // 2
            doc = fitz.open(pdf_path)
            doc.select(chunk_to_test[:mid])
            size = len(doc.tobytes(garbage=3))
            doc.close()
            
            if size <= max_bytes:
                best_split = mid
                low = mid + 1 
            else:
                high = mid - 1
                
        doc = fitz.open(pdf_path)
        doc.select(chunk_to_test[:best_split])
        out_name = f"{base_name}_part{part_number}_{run_suffix}.pdf"
        out_path = os.path.join(output_dir, out_name)
        
        doc.save(out_path, garbage=4, deflate=True)
        final_size = os.path.getsize(out_path)
        doc.close()
        
        if best_split == 1 and final_size > max_bytes:
            log_cb(f"  Salva particao: {out_name} ({final_size / (1024*1024):.2f} MB, 1 pág) [Aviso: Página excede {max_mb}MB]")
        else:
            log_cb(f"  Salva particao: {out_name} ({final_size / (1024*1024):.2f} MB, {best_split} págs)")
            
        remaining_pages = remaining_pages[best_split:]
        part_number += 1
            
    log_cb("Processo de divisao finalizado com sucesso!")

# Threads PyQt
class AnalyzeThread(QThread):
    log_signal = pyqtSignal(str)
    done_signal = pyqtSignal(list)
    error_signal = pyqtSignal(str)

    def __init__(self, pdf_path):
        super().__init__()
        self.pdf_path = pdf_path

    def run(self):
        try:
            self.log_signal.emit("Analisando estrutura (PyMuPDF)...")
            parser = SumarioParser(self.pdf_path, logger_signal=self.log_signal)
            docs = parser.parse()
            self.log_signal.emit(f"Análise concluída. {len(docs)} documentos encontrados.")
            self.done_signal.emit(docs)
        except Exception as e:
            self.error_signal.emit(f"Erro na análise: {str(e)}")

class SplitThread(QThread):
    log_signal = pyqtSignal(str)
    done_signal = pyqtSignal()
    error_signal = pyqtSignal(str)

    def __init__(self, pdf_path, output_dir, selected_pages):
        super().__init__()
        self.pdf_path = pdf_path
        self.output_dir = output_dir
        self.selected_pages = selected_pages

    def run(self):
        try:
            orig_size_mb = os.path.getsize(self.pdf_path) / (1024 * 1024)
            self.log_signal.emit(f"  Tamanho do PDF original: {orig_size_mb:.2f} MB")
            if orig_size_mb > 50:
                self.log_signal.emit("  O arquivo tem mais de 50 MB, aplicando divisão em partes de 45 MB.")
            else:
                self.log_signal.emit("  O arquivo tem menos de 50 MB, mas a verificação de 45 MB continuará ativa.")
                
            split_pdf_files(
                pdf_path=self.pdf_path, 
                output_dir=self.output_dir, 
                selected_pages=self.selected_pages, 
                max_mb=45, 
                log_cb=self.log_signal.emit
            )
            self.done_signal.emit()
        except Exception as e:
            import traceback
            print(traceback.format_exc())
            self.error_signal.emit(f"Erro fatal na divisão: {str(e)}")

class UpdateCheckThread(QThread):
    update_available = pyqtSignal(str, str, str)  # version, filename, download_url
    check_failed = pyqtSignal(str)
    check_finished = pyqtSignal()

    def run(self):
        checked_ok = False
        try:
            req = urllib.request.Request(
                GITHUB_RELEASES_API,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"{APP_NAME}/{APP_VERSION}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            checked_ok = True

            remote_version = str(payload.get("tag_name") or payload.get("name") or "").strip()
            if not remote_version:
                return

            asset = pick_installer_asset(payload.get("assets") or [])
            if not asset:
                return

            download_url = str(asset.get("browser_download_url") or "")
            filename = str(asset.get("name") or f"{APP_NAME}_{remote_version}{_installer_extension()}")
            if download_url and version_is_newer(remote_version, APP_VERSION):
                self.update_available.emit(remote_version.lstrip("vV"), filename, download_url)
        except urllib.error.HTTPError as exc:
            # 404 = ainda nao ha releases publicadas; conta como verificacao ok
            if exc.code == 404:
                checked_ok = True
            else:
                self.check_failed.emit(f"Falha ao verificar atualizações (HTTP {exc.code}).")
        except Exception as exc:
            self.check_failed.emit(f"Falha ao verificar atualizações: {exc}")
        finally:
            if checked_ok:
                mark_update_checked()
            self.check_finished.emit()

class InstallerDownloadThread(QThread):
    progress = pyqtSignal(int)
    finished_ok = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, download_url: str, filename: str):
        super().__init__()
        self.download_url = download_url
        self.filename = filename

    def run(self):
        dest_path = ""
        try:
            safe_name = os.path.basename(self.filename) or f"{APP_NAME}-update{_installer_extension()}"
            dest_path = os.path.join(installer_download_dir(), safe_name)
            req = urllib.request.Request(
                self.download_url,
                headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp, open(dest_path, "wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                chunk_size = 1024 * 256
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        self.progress.emit(min(100, int(downloaded * 100 / total)))
                    else:
                        self.progress.emit(-1)
            self.progress.emit(100)
            self.finished_ok.emit(dest_path)
        except Exception as exc:
            try:
                if dest_path and os.path.exists(dest_path):
                    os.remove(dest_path)
            except Exception:
                pass
            self.failed.emit(str(exc))

class DebInstallThread(QThread):
    succeeded = pyqtSignal(bool)  # havia atalho antigo em ~/.local
    failed = pyqtSignal(str, bool)  # mensagem, cancelada

    def __init__(self, installer_path: str):
        super().__init__()
        self.installer_path = installer_path

    def run(self):
        try:
            had_shadow = user_local_install_shadows_system()
            install_deb_package(self.installer_path)
            retire_user_local_install()
            self.succeeded.emit(had_shadow)
        except DebInstallCancelled:
            self.failed.emit("Instalação cancelada.", True)
        except Exception as exc:
            self.failed.emit(str(exc), False)

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Fracionador e Sanitizador de PDF (PJe) para LLMs — {APP_NAME} {APP_VERSION}")
        self.resize(1000, 800)
        self.state = AppState()
        self.update_thread = None
        self.download_thread = None
        self.install_thread = None
        self.download_progress = None
        app_icon_path = resource_path("kiwi-splitter.ico")
        if os.path.exists(app_icon_path):
            self.setWindowIcon(QIcon(app_icon_path))
        
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        self.main_layout = QVBoxLayout(main_widget)
        layout = self.main_layout

        # Estado do painel de log (visível por padrão) e timer de debounce do resize.
        self._log_visible = True
        self._log_stretch_visible = 2
        self._table_stretch_visible = 3
        self._log_anim = None
        self._resize_debounce_ms = 80
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._on_debounced_resize)
        
        # Sec 0: Application VISUAL Title
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)

        lbl_title = QLabel(
            "<b>Fracionador e Sanitizador de PDF (PJe) para LLMs</b>"
            f"<br><span style='font-size:10pt;font-weight:normal;'>Versão {APP_VERSION}</span>"
        )
        font = lbl_title.font()
        font.setPointSize(font.pointSize() + 2)
        lbl_title.setFont(font)
        lbl_title.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)

        lbl_logo = QLabel()
        lbl_logo.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        logo_pixmap = QPixmap(resource_path("KiwiSplitterSquared.png"))
        if not logo_pixmap.isNull():
            lbl_logo.setPixmap(logo_pixmap.scaledToHeight(56, Qt.TransformationMode.SmoothTransformation))

        header_row.addStretch(1)
        header_row.addWidget(lbl_title)
        header_row.addStretch(1)
        header_row.addWidget(lbl_logo)
        layout.addLayout(header_row)

        line_title = QFrame()
        line_title.setFrameShape(QFrame.Shape.HLine)
        line_title.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(line_title)
        
        # Sec 1: File Selection
        layout.addWidget(QLabel("<b>Seleção de Arquivos para Divisão/Extração</b>"))
        
        row_pdf = QHBoxLayout()
        self.pdf_input = QLineEdit()
        self.pdf_input.setReadOnly(True)
        btn_pdf = QPushButton("Selecionar PDF")
        btn_pdf.clicked.connect(self.select_pdf)
        row_pdf.addWidget(self.pdf_input)
        row_pdf.addWidget(btn_pdf)
        layout.addLayout(row_pdf)
        
        row_dest = QHBoxLayout()
        self.dest_input = QLineEdit()
        self.dest_input.setReadOnly(True)
        if self.state.output_dir:
            self.dest_input.setText(self.state.output_dir)
        btn_dest = QPushButton("Selecionar Pasta")
        btn_dest.clicked.connect(self.select_dest)
        row_dest.addWidget(self.dest_input)
        row_dest.addWidget(btn_dest)
        layout.addLayout(row_dest)
        
        # Sec 2: Buttons
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(line)
        
        row_btns = QHBoxLayout()
        self.btn_analyze = QPushButton("Analisar Estrutura")
        self.btn_analyze.setStyleSheet("background-color: #2196F3; color: white;")
        self.btn_analyze.clicked.connect(self.on_analyze)
        
        self.btn_split = QPushButton("Extrair e Dividir Selecionados")
        self.btn_split.setStyleSheet("background-color: #4CAF50; color: white;")
        self.btn_split.clicked.connect(self.on_split)
        
        btn_save_log = QPushButton("Salvar Log")
        btn_save_log.setStyleSheet("background-color: #FF5722; color: white;")
        btn_save_log.clicked.connect(self.save_log)
        
        row_btns.addWidget(self.btn_analyze)
        row_btns.addWidget(self.btn_split)
        row_btns.addWidget(btn_save_log)
        layout.addLayout(row_btns)
        
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0) # Indeterminate
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)
        
        # Sec 3: Documents Table
        layout.addWidget(QLabel("<b>Documentos Identificados:</b>"))
        self.chk_select_all = QCheckBox("Marcar Todos / Desmarcar Todos")
        self.chk_select_all.setChecked(True)
        self.chk_select_all.stateChanged.connect(self.on_select_all)
        layout.addWidget(self.chk_select_all)
        
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels([
            "Incluir", "ID PJe", "Documento", "Tipo", "Páginas", "Tokens Est.", "Bytes Est."
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.setMinimumHeight(120)
        layout.addWidget(self.table, self._table_stretch_visible)

        token_row = QHBoxLayout()
        token_row.addWidget(QLabel("Estimativa para:"))
        self.cmb_token_provider = QComboBox()
        for key, label in TOKEN_PROVIDER_LABELS.items():
            self.cmb_token_provider.addItem(label, key)
        idx = self.cmb_token_provider.findData(self.state.token_provider)
        if idx >= 0:
            self.cmb_token_provider.setCurrentIndex(idx)
        self.cmb_token_provider.setToolTip(
            "OpenAI usa tiktoken (cl100k). Gemini/AI Studio usa SentencePiece Gemma3 "
            "com margem de ~6% observada no upload do AI Studio. "
            "A contagem é do texto embutido do PDF — OCR/Markdown pode divergir."
        )
        self.cmb_token_provider.currentIndexChanged.connect(self.on_token_provider_changed)
        token_row.addWidget(self.cmb_token_provider, 1)
        layout.addLayout(token_row)
        
        self.lbl_totals = QLabel(
            "Selecionados: 0 documentos | Total Estimado: ~0 tokens | ~0 B"
        )
        layout.addWidget(self.lbl_totals)
        
        # Sec 4: Logs (cabeçalho fixo + container animável)
        log_header = QHBoxLayout()
        log_header.setContentsMargins(0, 0, 0, 0)
        log_header.addWidget(QLabel("<b>Log de Execução:</b>"))
        log_header.addStretch(1)
        self.btn_toggle_log = QPushButton()
        self.btn_toggle_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_log.setToolTip("Alternar a exibição do log de execução")
        self.btn_toggle_log.setStyleSheet(
            "QPushButton {"
            "  background-color: #E1BEE7;"
            "  color: #4A148C;"
            "  border: 1px solid #CE93D8;"
            "  border-radius: 4px;"
            "  padding: 6px 14px;"
            "  font-weight: bold;"
            "}"
            "QPushButton:hover {"
            "  background-color: #CE93D8;"
            "}"
            "QPushButton:pressed {"
            "  background-color: #BA68C8;"
            "}"
        )
        self.btn_toggle_log.clicked.connect(self.toggle_log_visibility)
        log_header.addWidget(self.btn_toggle_log)
        layout.addLayout(log_header)

        self.log_container = QWidget()
        self.log_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.log_container.setMinimumHeight(0)
        log_container_layout = QVBoxLayout(self.log_container)
        log_container_layout.setContentsMargins(0, 0, 0, 0)
        log_container_layout.setSpacing(0)
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setMinimumHeight(100)
        self.log_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        log_container_layout.addWidget(self.log_area)
        layout.addWidget(self.log_container, self._log_stretch_visible)

        self._log_anim = QPropertyAnimation(self.log_container, b"maximumHeight", self)
        self._log_anim.setDuration(280)
        self._log_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._log_anim.finished.connect(self._on_log_anim_finished)

        self._update_toggle_log_button()
        
        self.analyze_thread = None
        self.split_thread = None

    def _update_toggle_log_button(self):
        """Atualiza ícone/texto do botão conforme o estado atual do log."""
        if self._log_visible:
            self.btn_toggle_log.setText("▼  Ocultar log")
            self.btn_toggle_log.setToolTip("Ocultar o log de execução")
        else:
            self.btn_toggle_log.setText("▶  Exibir log")
            self.btn_toggle_log.setToolTip("Exibir o log de execução")

    def _compute_log_target_height(self) -> int:
        """Calcula altura alvo do log com base no espaço flexível disponível."""
        flex = self.table.height() + max(self.log_container.height(), 0)
        if flex < 200:
            flex = max(220, int(self.height() * 0.38))
        target = int(flex * 0.36)
        return max(120, min(target, 420))

    def _lock_log_container_hidden(self):
        """Trava a altura do container do log em 0 (usado com log oculto)."""
        self.main_layout.setStretchFactor(self.log_container, 0)
        self.main_layout.setStretchFactor(self.table, 1)
        self.log_container.setMinimumHeight(0)
        self.log_container.setMaximumHeight(0)
        self.log_area.setMinimumHeight(0)

    def _unlock_log_container_visible(self):
        """Libera restrições de altura para o log participar do layout."""
        self.log_area.setMinimumHeight(100)
        self.log_container.setMinimumHeight(0)
        self.log_container.setMaximumHeight(_QWIDGETSIZE_MAX)
        self.main_layout.setStretchFactor(self.table, self._table_stretch_visible)
        self.main_layout.setStretchFactor(self.log_container, self._log_stretch_visible)

    def _on_log_anim_finished(self):
        if self._log_visible:
            self._unlock_log_container_visible()
            self._distribute_vertical_space()
        else:
            self._lock_log_container_hidden()

    def toggle_log_visibility(self):
        """Alterna a exibição do log com animação suave de altura."""
        if self._log_anim is not None and self._log_anim.state() == QAbstractAnimation.State.Running:
            self._log_anim.stop()

        if self._log_visible:
            start_h = max(self.log_container.height(), 1)
            self._log_visible = False
            self._update_toggle_log_button()
            self.main_layout.setStretchFactor(self.log_container, 0)
            self.main_layout.setStretchFactor(self.table, 1)
            self.log_container.setMaximumHeight(start_h)
            self._log_anim.setStartValue(start_h)
            self._log_anim.setEndValue(0)
            self._log_anim.start()
        else:
            target_h = self._compute_log_target_height()
            self._log_visible = True
            self._update_toggle_log_button()
            self.log_area.setMinimumHeight(100)
            self.log_container.setMinimumHeight(0)
            self.log_container.setMaximumHeight(0)
            self.main_layout.setStretchFactor(self.table, self._table_stretch_visible)
            self.main_layout.setStretchFactor(self.log_container, self._log_stretch_visible)
            self._log_anim.setStartValue(0)
            self._log_anim.setEndValue(target_h)
            self._log_anim.start()

    def _distribute_vertical_space(self):
        """Distribui o espaço vertical entre a tabela e o log quando ambos estão visíveis."""
        if not self._log_visible:
            return
        if self._log_anim is not None and self._log_anim.state() == QAbstractAnimation.State.Running:
            return

        available = self.table.height() + self.log_container.height()
        if available < 180:
            return

        log_h = max(120, int(available * 0.36))
        log_h = min(log_h, int(available * 0.45))
        table_h = available - log_h
        if table_h < 120:
            table_h = 120
            log_h = max(100, available - table_h)

        self.table.setMinimumHeight(min(120, table_h))
        self.log_area.setMinimumHeight(min(100, log_h))
        self.log_container.setMinimumHeight(0)
        self.log_container.setMaximumHeight(_QWIDGETSIZE_MAX)
        self.main_layout.setStretchFactor(self.table, self._table_stretch_visible)
        self.main_layout.setStretchFactor(self.log_container, self._log_stretch_visible)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_timer.start(self._resize_debounce_ms)

    def _on_debounced_resize(self):
        """Aplica política de altura após resize, com debounce para evitar recálculos excessivos."""
        if self._log_anim is not None and self._log_anim.state() == QAbstractAnimation.State.Running:
            return
        if not self._log_visible:
            self._lock_log_container_hidden()
            return
        self._distribute_vertical_space()

    def schedule_update_check(self):
        if not should_check_for_updates_today():
            return
        self.update_thread = UpdateCheckThread()
        self.update_thread.update_available.connect(self.on_update_available)
        self.update_thread.check_failed.connect(self.on_update_check_failed)
        self.update_thread.start()

    def on_update_check_failed(self, message: str):
        self.log(message)

    def on_update_available(self, remote_version: str, filename: str, download_url: str):
        self.log(f"Nova versão disponível: {remote_version} (atual: {APP_VERSION}).")
        if sys.platform.startswith("linux"):
            action = (
                "Deseja baixar e instalar agora?\n"
                "O sistema pede a senha de administrador para substituir "
                "a versão aberta pelo menu de aplicativos."
            )
        else:
            action = "Deseja baixar e executar o instalador agora?"
        reply = QMessageBox.question(
            self,
            "Atualização disponível",
            (
                f"Há uma nova versão do {APP_NAME}.\n\n"
                f"Versão instalada: {APP_VERSION}\n"
                f"Versão disponível: {remote_version}\n\n"
                f"{action}\n"
                f"(Também disponível em {GITHUB_RELEASES_PAGE})"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.log("Atualização adiada pelo usuário.")
            return

        self.download_progress = QProgressDialog(
            f"Baixando {filename}...",
            "Cancelar",
            0,
            100,
            self,
        )
        self.download_progress.setWindowTitle("Download do instalador")
        self.download_progress.setWindowModality(Qt.WindowModality.WindowModal)
        self.download_progress.setMinimumDuration(0)
        self.download_progress.setValue(0)
        self.download_progress.canceled.connect(self.on_download_canceled)

        self.download_thread = InstallerDownloadThread(download_url, filename)
        self.download_thread.progress.connect(self.on_download_progress)
        self.download_thread.finished_ok.connect(self.on_download_finished)
        self.download_thread.failed.connect(self.on_download_failed)
        self.download_thread.start()

    def on_download_progress(self, percent: int):
        if not self.download_progress:
            return
        if percent < 0:
            self.download_progress.setRange(0, 0)
        else:
            if self.download_progress.maximum() == 0:
                self.download_progress.setRange(0, 100)
            self.download_progress.setValue(percent)

    def on_download_canceled(self):
        if self.download_thread and self.download_thread.isRunning():
            self.download_thread.terminate()
            self.download_thread.wait(2000)
        self.log("Download do instalador cancelado.")

    def on_download_failed(self, message: str):
        if self.download_progress:
            self.download_progress.close()
            self.download_progress = None
        self.log(f"Falha no download do instalador: {message}")
        QMessageBox.warning(
            self,
            "Falha no download",
            (
                f"Não foi possível baixar o instalador:\n{message}\n\n"
                f"Baixe manualmente em:\n{GITHUB_RELEASES_PAGE}"
            ),
        )

    def on_download_finished(self, installer_path: str):
        if self.download_progress:
            self.download_progress.close()
            self.download_progress = None
        self.log(f"Instalador baixado em: {installer_path}")
        if sys.platform.startswith("linux") and installer_path.lower().endswith(".deb"):
            self._start_deb_install(installer_path)
            return
        try:
            launch_downloaded_installer(installer_path)
        except Exception as exc:
            QMessageBox.warning(
                self,
                "Falha ao abrir instalador",
                (
                    f"O arquivo foi baixado, mas não foi possível abri-lo:\n{exc}\n\n"
                    f"Abra manualmente:\n{installer_path}"
                ),
            )
            return

        quit_reply = QMessageBox.question(
            self,
            "Instalador iniciado",
            (
                "O instalador foi iniciado.\n\n"
                "Recomenda-se fechar o Kiwi-Splitter antes de concluir a instalação.\n"
                "Deseja fechar o aplicativo agora?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if quit_reply == QMessageBox.StandardButton.Yes:
            self.close()

    def _start_deb_install(self, installer_path: str):
        self.download_progress = QProgressDialog(
            "Instalando a atualização…\n"
            "Confirme a senha de administrador se o sistema solicitar.",
            "",
            0,
            0,
            self,
        )
        self.download_progress.setWindowTitle("Instalando atualização")
        self.download_progress.setWindowModality(Qt.WindowModality.WindowModal)
        self.download_progress.setMinimumDuration(0)
        self.download_progress.setCancelButton(None)
        self.download_progress.show()
        self._pending_installer = installer_path
        self.install_thread = DebInstallThread(installer_path)
        self.install_thread.succeeded.connect(self.on_deb_install_finished)
        self.install_thread.failed.connect(self.on_deb_install_failed)
        self.install_thread.start()

    def on_deb_install_finished(self, had_shadow: bool):
        if self.download_progress:
            self.download_progress.close()
            self.download_progress = None
        if had_shadow:
            detail = (
                "O atalho antigo da sua pasta de usuário foi removido. "
                "Ele fazia o menu de aplicativos abrir a versão anterior."
            )
        else:
            detail = "A versão aberta pelo menu de aplicativos foi substituída."
        self.log("Atualização instalada.")
        quit_reply = QMessageBox.question(
            self,
            "Atualização instalada",
            (
                "A nova versão foi instalada.\n\n"
                f"{detail}\n\n"
                "Para usar essa versão, feche o Kiwi-Splitter e abra de novo pelo menu.\n"
                "Deseja fechar agora?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if quit_reply == QMessageBox.StandardButton.Yes:
            self.close()

    def on_deb_install_failed(self, message: str, cancelled: bool):
        if self.download_progress:
            self.download_progress.close()
            self.download_progress = None
        if cancelled:
            self.log("Instalação da atualização cancelada.")
            return
        self.log(f"Falha ao instalar a atualização: {message}")
        downloaded = getattr(self, "_pending_installer", "")
        manual = f"\n\nPara instalar o arquivo já baixado:\nsudo apt install {downloaded}" if downloaded else ""
        QMessageBox.warning(
            self,
            "Falha na instalação",
            (
                f"O pacote foi baixado, mas não foi instalado:\n{message}"
                f"{manual}\n\n"
                f"Você também pode baixar o instalador em:\n{GITHUB_RELEASES_PAGE}"
            ),
        )

    def log(self, msg: str):
        line = f"{ts()} {msg}"
        self.state.log_lines.append(line)
        self.log_area.append(line)

    def select_pdf(self):
        start_dir = self.state.last_pdf_dir or self.state.output_dir or ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Selecionar PDF", start_dir, "PDF Files (*.pdf)"
        )
        if path:
            self.state.documents.clear()
            self.state.log_lines.clear()
            self.log_area.clear()
            
            self.table.setRowCount(0)
            self.lbl_totals.setText(
                "Selecionados: 0 documentos | Total Estimado: ~0 tokens | ~0 B"
            )
            
            self.chk_select_all.blockSignals(True)
            self.chk_select_all.setChecked(True)
            self.chk_select_all.blockSignals(False)
            self.progress_bar.setVisible(False)
            
            self.state.pdf_path = path
            self.pdf_input.setText(path)
            self.state.remember_pdf_location(path)

            # Mantém pasta de destino lembrada; se ainda não houver, usa a do PDF.
            if not self.state.output_dir:
                self.state.remember_output_dir(os.path.dirname(path))
            self.dest_input.setText(self.state.output_dir)
                
            # Limpa lixo residual do PyMuPDF na RAM (C variables e arrays isolados de pdfs antigos)
            gc.collect()

            self.log(f"Pronto para novo processamento. PDF Selecionado: {path}")

    def select_dest(self):
        start_dir = self.state.output_dir or self.state.last_pdf_dir or ""
        path = QFileDialog.getExistingDirectory(self, "Selecionar Pasta de Destino", start_dir)
        if path:
            self.state.remember_output_dir(path)
            self.dest_input.setText(path)
            self.log(f"Destino: {path}")

    def on_analyze(self):
        if not self.state.pdf_path:
            self.log("Selecione um PDF primeiro.")
            return
            
        self.progress_bar.setVisible(True)
        self.btn_analyze.setEnabled(False)
        self.btn_split.setEnabled(False)
        
        self.analyze_thread = AnalyzeThread(self.state.pdf_path)
        self.analyze_thread.log_signal.connect(self.log)
        self.analyze_thread.error_signal.connect(self.log)
        self.analyze_thread.done_signal.connect(self.on_analyze_done)
        self.analyze_thread.start()

    def on_analyze_done(self, docs):
        self.state.documents = docs
        prev_selections = self.state.selections_cache.get(self.state.pdf_path, {})
        provider = self.cmb_token_provider.currentData() or self.state.token_provider
        self.state.token_provider = provider
        token_key = (
            "token_est_gemini"
            if provider == TOKEN_PROVIDER_GEMINI
            else "token_est_openai"
        )
        
        # Block signals briefly to prevent spamming updates
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        
        for d in docs:
            d["token_est"] = int(d.get(token_key, d.get("token_est", 0)) or 0)
            d["selected"] = prev_selections.get(d["id"], True)
            row_idx = self.table.rowCount()
            self.table.insertRow(row_idx)
            
            chk_widget = QWidget()
            chk_layout = QHBoxLayout(chk_widget)
            chk_layout.setContentsMargins(0, 0, 0, 0)
            chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chk = QCheckBox()
            chk.setChecked(d["selected"])
            if d.get("warn_on_unselect"):
                chk.setToolTip(
                    "Desmarcar o sumário pode comprometer a conversão no Kiwi Down."
                )
            # Use lambda with default arg to bind scope correctly
            chk.stateChanged.connect(lambda state, doc=d: self.on_doc_toggled(doc, state))
            chk_layout.addWidget(chk)
            self.table.setCellWidget(row_idx, 0, chk_widget)
            
            self.table.setItem(row_idx, 1, QTableWidgetItem(d.get("id", "")))
            desc = normalize_desc(d.get("description", d.get("display_name",""))).replace(f"(ID: {d.get('id','')})","").strip()
            self.table.setItem(row_idx, 2, QTableWidgetItem(desc))
            self.table.setItem(row_idx, 3, QTableWidgetItem(d.get("type", "Desconhecido")))
            
            p_label = "-" if d.get("id") == "capa" else f"{d.get('start_page',0)+1} a {d.get('end_page',0)+1}" if d.get("end_page", d.get("start_page",0)) != d.get("start_page",0) else f"{d.get('start_page',0)+1}"
            pages_item = QTableWidgetItem(p_label)
            pages_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row_idx, 4, pages_item)
            tokens_item = QTableWidgetItem(str(d.get("token_est", 0)))
            tokens_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row_idx, 5, tokens_item)

            bytes_est = int(d.get("bytes_est", 0) or 0)
            bytes_item = QTableWidgetItem(format_bytes(bytes_est))
            bytes_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            bytes_item.setData(Qt.ItemDataRole.UserRole, bytes_est)
            bytes_item.setToolTip(
                f"{bytes_est:,} bytes — estimativa do subconjunto PDF sanitizado "
                "(próximo ao tamanho do arquivo convertido para este documento)."
            )
            self.table.setItem(row_idx, 6, bytes_item)

        self.table.blockSignals(False)
        self.update_totals()
        
        self.progress_bar.setVisible(False)
        self.btn_analyze.setEnabled(True)
        self.btn_split.setEnabled(True)

    def _confirm_sumario_unselect(self) -> bool:
        reply = QMessageBox.warning(
            self,
            "Excluir Sumário?",
            (
                "A exclusão do sumário poderá comprometer a conversão do arquivo PDF "
                "para markdown, quando utilizado o aplicativo Kiwi Down.\n\n"
                "Deseja excluir o sumário mesmo assim?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _set_doc_checkbox(self, doc, checked: bool):
        try:
            row_idx = self.state.documents.index(doc)
        except ValueError:
            return
        widget = self.table.cellWidget(row_idx, 0)
        if not widget:
            return
        chk = widget.layout().itemAt(0).widget()
        if chk is None:
            return
        chk.blockSignals(True)
        chk.setChecked(checked)
        chk.blockSignals(False)

    def on_doc_toggled(self, doc, state):
        checked = bool(state)
        if not checked and doc.get("warn_on_unselect"):
            if not self._confirm_sumario_unselect():
                self._set_doc_checkbox(doc, True)
                doc["selected"] = True
                self.update_totals()
                return
        doc["selected"] = checked
        self.update_totals()

    def on_token_provider_changed(self, _index: int = 0):
        provider = self.cmb_token_provider.currentData()
        if not provider:
            provider = DEFAULT_TOKEN_PROVIDER
        self.state.token_provider = provider
        key = (
            "token_est_gemini"
            if provider == TOKEN_PROVIDER_GEMINI
            else "token_est_openai"
        )
        for d in self.state.documents:
            d["token_est"] = int(d.get(key, d.get("token_est", 0)) or 0)
        # Atualiza só a coluna de tokens sem remontar a tabela inteira.
        for row_idx, d in enumerate(self.state.documents):
            item = self.table.item(row_idx, 5)
            if item is not None:
                item.setText(str(d.get("token_est", 0)))
        self.update_totals()

    def update_totals(self):
        selected_count = sum(1 for d in self.state.documents if d.get("selected"))
        toks = sum(int(d.get("token_est", 0)) for d in self.state.documents if d.get("selected"))
        bytes_total = sum(int(d.get("bytes_est", 0) or 0) for d in self.state.documents if d.get("selected"))
        all_checked = (selected_count == len(self.state.documents)) if self.state.documents else False
        provider_label = TOKEN_PROVIDER_LABELS.get(
            self.state.token_provider, TOKEN_PROVIDER_LABELS[DEFAULT_TOKEN_PROVIDER]
        )
        
        self.lbl_totals.setText(
            f"Selecionados: {selected_count} documentos | "
            f"Total Estimado ({provider_label}): ~{toks:,} tokens | "
            f"~{format_bytes(bytes_total)} "
            f"| texto embutido / PDF sanitizado"
        )
        
        self.chk_select_all.blockSignals(True)
        self.chk_select_all.setChecked(all_checked)
        self.chk_select_all.blockSignals(False)
        
        if self.state.pdf_path:
            self.state.selections_cache[self.state.pdf_path] = {d["id"]: d.get("selected", True) for d in self.state.documents}
            self.state.save_selections()

    def on_select_all(self, state):
        is_checked = bool(state)
        keep_sumario = False
        if not is_checked:
            sumario_selected = any(
                d.get("warn_on_unselect") and d.get("selected")
                for d in self.state.documents
            )
            if sumario_selected and not self._confirm_sumario_unselect():
                keep_sumario = True

        self.table.blockSignals(True)
        for i, d in enumerate(self.state.documents):
            if keep_sumario and d.get("warn_on_unselect"):
                d["selected"] = True
                widget = self.table.cellWidget(i, 0)
                if widget:
                    chk = widget.layout().itemAt(0).widget()
                    chk.blockSignals(True)
                    chk.setChecked(True)
                    chk.blockSignals(False)
                continue
            d["selected"] = is_checked
            widget = self.table.cellWidget(i, 0)
            if widget:
                chk = widget.layout().itemAt(0).widget()
                chk.setChecked(is_checked)
        self.table.blockSignals(False)
        self.update_totals()

    def on_split(self):
        if not self.state.documents:
            self.log("Analise a estrutura primeiro.")
            return

        selected_docs = [d for d in self.state.documents if d.get('selected', True)]
        if not selected_docs:
            self.log("Nenhum documento selecionado.")
            return

        openai_total = sum(int(d.get("token_est_openai") or 0) for d in selected_docs)
        gemini_total = sum(int(d.get("token_est_gemini") or 0) for d in selected_docs)
        self.log(
            "Total estimado (documentos selecionados / arquivo sanitizado): "
            f"openai={openai_total} gemini={gemini_total}"
        )
        self.log("Iniciando divisão e extração dos documentos...")
        
        selected_pages = []
        for d in selected_docs:
            for p in range(d['start_page'], d['end_page'] + 1):
                if p not in selected_pages:
                    selected_pages.append(p)
        selected_pages.sort()
        
        self.progress_bar.setVisible(True)
        self.btn_analyze.setEnabled(False)
        self.btn_split.setEnabled(False)
        
        self.split_thread = SplitThread(self.state.pdf_path, self.state.output_dir, selected_pages)
        self.split_thread.log_signal.connect(self.log)
        self.split_thread.error_signal.connect(self.log)
        self.split_thread.done_signal.connect(self.on_split_done)
        self.split_thread.start()

    def on_split_done(self):
        self.progress_bar.setVisible(False)
        self.btn_analyze.setEnabled(True)
        self.btn_split.setEnabled(True)

    def save_log(self):
        try:
            pdf_stem = os.path.splitext(os.path.basename(self.state.pdf_path))[0] if self.state.pdf_path else "log"
            fname = f"{pdf_stem}_log_split_{file_timestamp_suffix()}.txt"
            path = os.path.join(self.state.output_dir, fname)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(self.state.log_lines))
            self.log(f"Log salvo em: {path}")
        except Exception as ex:
            self.log(f"Erro ao salvar log: {ex}")

    def closeEvent(self, event):
        """Disparado quando a janela é fechada (X, Alt+F4 ou Gerenciador)"""
        try:
            # Encerramento preventivo de Threads longas ainda rodando órfãs
            if getattr(self, 'analyze_thread', None) and self.analyze_thread.isRunning():
                self.analyze_thread.terminate()
                self.analyze_thread.wait()
            
            if getattr(self, 'split_thread', None) and self.split_thread.isRunning():
                self.split_thread.terminate()
                self.split_thread.wait()

            if getattr(self, 'update_thread', None) and self.update_thread.isRunning():
                self.update_thread.terminate()
                self.update_thread.wait(1000)

            if getattr(self, 'download_thread', None) and self.download_thread.isRunning():
                self.download_thread.terminate()
                self.download_thread.wait(1000)

            # Não mata o apt/pkexec: interromper no meio deixa o pacote pela metade.
            if getattr(self, 'install_thread', None) and self.install_thread.isRunning():
                self.install_thread.wait(1500)
                
            # Limpa todos os arrays que poderiam reter caches binários na memória do PyMuPDF
            self.state.documents.clear()
            self.state.log_lines.clear()
            
            # Invoca explicitamente a coleção de todas as C-Bindings em memória RAM
            import gc
            gc.collect()
        except:
            pass
            
        # Confirma e fecha a janela para o Windows
        event.accept()

def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    if sys.platform.startswith("linux"):
        app.setDesktopFileName("kiwi-splitter")
    app_icon_path = resource_path("kiwi-splitter.ico")
    if os.path.exists(app_icon_path):
        app.setWindowIcon(QIcon(app_icon_path))

    splash = None
    movie = None
    splash_path = resource_path("kiwi_splitter_splash.gif")
    if os.path.exists(splash_path):
        candidate_movie = QMovie(splash_path)
        if candidate_movie.isValid():
            movie = candidate_movie
            movie.jumpToFrame(0)

            splash = QWidget(
                None,
                Qt.WindowType.SplashScreen
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint,
            )
            splash.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            splash.setStyleSheet("background: transparent; border: none; margin: 0; padding: 0;")
            splash_layout = QVBoxLayout(splash)
            splash_layout.setContentsMargins(0, 0, 0, 0)
            splash_layout.setSpacing(0)
            splash_label = QLabel(splash)
            splash_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            splash_label.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            splash_label.setStyleSheet("background: transparent; border: none; margin: 0; padding: 0;")
            splash_layout.addWidget(splash_label)

            corner_radius = 28

            def _update_splash_frame(_frame_number: int = 0):
                frame = movie.currentPixmap()
                if frame.isNull():
                    return
                rounded = pixmap_with_rounded_corners(frame, corner_radius)
                splash_label.setPixmap(rounded)
                splash.resize(rounded.size())

            movie.frameChanged.connect(_update_splash_frame)
            movie.start()
            _update_splash_frame()
            splash.show()
            app.processEvents()
        else:
            movie = None

    win = MainWindow()

    def _show_main_window():
        if movie is not None:
            movie.stop()
        win.show()
        if splash is not None:
            splash.close()
        QTimer.singleShot(1200, win.schedule_update_check)

    if splash is not None:
        QTimer.singleShot(3000, _show_main_window)
    else:
        _show_main_window()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
