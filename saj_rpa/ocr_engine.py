"""Motor de OCR nativo do Windows (Windows.Media.Ocr pt-BR) via worker persistente.

Mantém uma única instância PowerShell/.NET em memória (~100-180ms por chamada),
sem exigir Tesseract, OpenCV ou dependências C que quebrem no Python 3.15.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from typing import Any

from .config import extrair_cnj, normalizar_texto

logger = logging.getLogger(__name__)


_PS_WORKER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -ReferencedAssemblies System.Drawing @"
using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;

public class CaptureHelper {
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    public struct RECT { public int Left, Top, Right, Bottom; }

    public static Bitmap CaptureHwnd(IntPtr hwnd, bool useScreen, int cropX, int cropY, int cropW, int cropH) {
        RECT r;
        if (!GetWindowRect(hwnd, out r)) return null;
        int w = r.Right - r.Left;
        int h = r.Bottom - r.Top;
        if (w <= 0 || h <= 0) return null;

        Bitmap full = new Bitmap(w, h, PixelFormat.Format32bppArgb);
        using (Graphics g = Graphics.FromImage(full)) {
            if (useScreen) {
                g.CopyFromScreen(r.Left, r.Top, 0, 0, new Size(w, h), CopyPixelOperation.SourceCopy);
            } else {
                IntPtr hdc = g.GetHdc();
                bool ok = PrintWindow(hwnd, hdc, 2);
                g.ReleaseHdc(hdc);
                if (!ok) {
                    g.CopyFromScreen(r.Left, r.Top, 0, 0, new Size(w, h), CopyPixelOperation.SourceCopy);
                }
            }
        }

        if (cropW > 0 && cropH > 0) {
            int cx = Math.Max(0, Math.Min(cropX, w - 1));
            int cy = Math.Max(0, Math.Min(cropY, h - 1));
            int cw = Math.Min(cropW, w - cx);
            int ch = Math.Min(cropH, h - cy);
            if (cw > 0 && ch > 0) {
                Bitmap cropped = full.Clone(new Rectangle(cx, cy, cw, ch), full.PixelFormat);
                full.Dispose();
                return cropped;
            }
        }
        return full;
    }

    // Mede a fração de pixels de texto ("tinta") dentro de uma célula da grade,
    // estimando a cor de fundo predominante (moda quantizada) no próprio interior da célula.
    public static double CellInkRatio(Bitmap bmp, int x1, int y1, int x2, int y2) {
        int left = Math.Max(0, Math.Min(x1 + 3, bmp.Width - 1));
        int right = Math.Max(left + 1, Math.Min(x2 - 3, bmp.Width));
        int top = Math.Max(0, Math.Min(y1 + 2, bmp.Height - 1));
        int bottom = Math.Max(top + 1, Math.Min(y2 - 2, bmp.Height));
        if (right - left < 6 || bottom - top < 4) return 0.0;

        var buckets = new System.Collections.Generic.Dictionary<int, int>();
        int bestKey = 0, bestCount = 0;
        for (int y = top; y < bottom; y++) {
            for (int x = left; x < right; x++) {
                Color c = bmp.GetPixel(x, y);
                int key = ((c.R >> 4) << 8) | ((c.G >> 4) << 4) | (c.B >> 4);
                int cnt = buckets.ContainsKey(key) ? buckets[key] + 1 : 1;
                buckets[key] = cnt;
                if (cnt > bestCount) { bestCount = cnt; bestKey = key; }
            }
        }
        int bgR = ((bestKey >> 8) & 0xF) * 16 + 8;
        int bgG = ((bestKey >> 4) & 0xF) * 16 + 8;
        int bgB = (bestKey & 0xF) * 16 + 8;

        int total = 0, ink = 0;
        for (int y = top; y < bottom; y++) {
            for (int x = left; x < right; x++) {
                Color c = bmp.GetPixel(x, y);
                int diff = Math.Abs(c.R - bgR) + Math.Abs(c.G - bgG) + Math.Abs(c.B - bgB);
                if (diff > 95) ink++;
                total++;
            }
        }
        return total > 0 ? (double)ink / (double)total : 0.0;
    }
}
"@

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
$ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()

function RunOcrOnBitmap([System.Drawing.Bitmap]$bmp, [int]$scale) {
    $w = $bmp.Width
    $h = $bmp.Height
    $scaled = New-Object System.Drawing.Bitmap(($w * $scale), ($h * $scale))
    $g = [System.Drawing.Graphics]::FromImage($scaled)
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.DrawImage($bmp, 0, 0, $w * $scale, $h * $scale)
    $g.Dispose()

    $ms = New-Object System.IO.MemoryStream
    $scaled.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
    $scaled.Dispose()
    $ms.Position = 0

    $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $sbm = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Await ($ocrEngine.RecognizeAsync($sbm)) ([Windows.Media.Ocr.OcrResult])
    $ms.Dispose()

    $lines = @()
    foreach ($line in $res.Lines) {
        $words = @()
        $minX = 999999; $minY = 999999; $maxX = 0; $maxY = 0
        foreach ($wd in $line.Words) {
            $wx = [Math]::Round($wd.BoundingRect.X / $scale, 1)
            $wy = [Math]::Round($wd.BoundingRect.Y / $scale, 1)
            $ww = [Math]::Round($wd.BoundingRect.Width / $scale, 1)
            $wh = [Math]::Round($wd.BoundingRect.Height / $scale, 1)
            if ($wx -lt $minX) { $minX = $wx }
            if ($wy -lt $minY) { $minY = $wy }
            if (($wx + $ww) -gt $maxX) { $maxX = $wx + $ww }
            if (($wy + $wh) -gt $maxY) { $maxY = $wy + $wh }
            $words += @{ text = $wd.Text; x = $wx; y = $wy; w = $ww; h = $wh }
        }
        $lines += @{
            text = $line.Text
            x = $minX
            y = $minY
            w = [Math]::Round($maxX - $minX, 1)
            h = [Math]::Round($maxY - $minY, 1)
            words = $words
        }
    }
    return $lines
}

Write-Output '{"ready":true}'
[Console]::Out.Flush()

while (($rawLine = [Console]::In.ReadLine()) -ne $null) {
    if ([string]::IsNullOrWhiteSpace($rawLine)) { continue }
    try {
        $req = $rawLine | ConvertFrom-Json
        $cmd = $req.cmd
        if ($cmd -eq 'quit') { break }
        if ($cmd -eq 'ping') {
            Write-Output '{"ok":true,"pong":true}'
            [Console]::Out.Flush()
            continue
        }
        if ($cmd -eq 'ocr_hwnd') {
            $hwnd = [IntPtr][Int64]$req.hwnd
            $useScreen = if ($null -ne $req.use_screen) { [bool]$req.use_screen } else { $true }
            $scale = if ($req.scale) { [int]$req.scale } else { 2 }
            $cx = if ($req.crop) { [int]$req.crop[0] } else { 0 }
            $cy = if ($req.crop) { [int]$req.crop[1] } else { 0 }
            $cw = if ($req.crop) { [int]$req.crop[2] } else { 0 }
            $ch = if ($req.crop) { [int]$req.crop[3] } else { 0 }
            $bmp = [CaptureHelper]::CaptureHwnd($hwnd, $useScreen, $cx, $cy, $cw, $ch)
            if ($null -eq $bmp) {
                Write-Output '{"ok":false,"error":"capture_failed"}'
                [Console]::Out.Flush()
                continue
            }
            $lines = RunOcrOnBitmap $bmp $scale
            $w = $bmp.Width; $h = $bmp.Height
            $bmp.Dispose()
            $resp = @{ ok = $true; width = $w; height = $h; lines = $lines }
            Write-Output ($resp | ConvertTo-Json -Depth 6 -Compress)
            [Console]::Out.Flush()
            continue
        }
        if ($cmd -eq 'ink_boxes') {
            $hwnd = [IntPtr][Int64]$req.hwnd
            $useScreen = if ($null -ne $req.use_screen) { [bool]$req.use_screen } else { $true }
            $bmp = [CaptureHelper]::CaptureHwnd($hwnd, $useScreen, 0, 0, 0, 0)
            if ($null -eq $bmp) {
                Write-Output '{"ok":false,"error":"capture_failed"}'
                [Console]::Out.Flush()
                continue
            }
            $ratios = @()
            foreach ($b in $req.boxes) {
                $r = [CaptureHelper]::CellInkRatio($bmp, [int]$b[0], [int]$b[1], [int]$b[2], [int]$b[3])
                $ratios += [Math]::Round($r, 5)
            }
            $bmp.Dispose()
            $resp = @{ ok = $true; ratios = $ratios }
            Write-Output ($resp | ConvertTo-Json -Depth 4 -Compress)
            [Console]::Out.Flush()
            continue
        }
        Write-Output '{"ok":false,"error":"unknown_cmd"}'
        [Console]::Out.Flush()
    } catch {
        $err = @{ ok = $false; error = $_.Exception.Message }
        Write-Output ($err | ConvertTo-Json -Compress)
        [Console]::Out.Flush()
    }
}
"""


@dataclass
class OcrWord:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def x2(self) -> float:
        return self.x + self.w

    @property
    def y2(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class OcrLine:
    text: str
    x: float
    y: float
    w: float
    h: float
    words: list[OcrWord]

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class GridRow:
    cnj: str
    y_top: float
    y_bottom: float
    y_center: float
    x_processo: float
    alocado_texto: str
    ink_ratio: float
    alocado_vazio: bool


@dataclass
class GridScanResult:
    width: int
    height: int
    header_y: float | None
    col_processo: tuple[float, float] | None
    col_alocado: tuple[float, float] | None
    rows: list[GridRow]
    raw_headers: list[str]


class WindowsOcrWorker:
    """Wrapper gerenciado para o processo PowerShell persistente de OCR + inspeção de tinta."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PS_WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline().strip()
        if not ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Worker OCR falhou ao iniciar: {err}")
        data = json.loads(ready_line)
        if not data.get("ready"):
            raise RuntimeError(f"Resposta inesperada do worker OCR: {data}")

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.poll() is None and self._proc.stdin:
                self._proc.stdin.write('{"cmd":"quit"}\n')
                self._proc.stdin.flush()
                self._proc.wait(timeout=3)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            self._proc = None

    def __enter__(self) -> "WindowsOcrWorker":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.start()
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Worker OCR encerrou inesperadamente: {err}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(f"Erro no worker OCR: {resp.get('error')}")
        return resp

    def ocr_hwnd(
        self,
        hwnd: int,
        crop: tuple[int, int, int, int] | None = None,
        scale: int = 2,
        use_screen: bool = True,
    ) -> tuple[int, int, list[OcrLine]]:
        payload: dict[str, Any] = {
            "cmd": "ocr_hwnd",
            "hwnd": int(hwnd),
            "scale": int(scale),
            "use_screen": bool(use_screen),
        }
        if crop:
            payload["crop"] = [int(c) for c in crop]
        resp = self._call(payload)
        lines: list[OcrLine] = []
        raw_lines = resp.get("lines") or []
        if isinstance(raw_lines, dict):
            raw_lines = [raw_lines]
        for ln in raw_lines:
            raw_words = ln.get("words") or []
            if isinstance(raw_words, dict):
                raw_words = [raw_words]
            words = [
                OcrWord(
                    text=str(w["text"]),
                    x=float(w["x"]),
                    y=float(w["y"]),
                    w=float(w["w"]),
                    h=float(w["h"]),
                )
                for w in raw_words
            ]
            lines.append(
                OcrLine(
                    text=str(ln["text"]),
                    x=float(ln["x"]),
                    y=float(ln["y"]),
                    w=float(ln["w"]),
                    h=float(ln["h"]),
                    words=words,
                )
            )
        return int(resp["width"]), int(resp["height"]), lines

    def ink_boxes(self, hwnd: int, boxes: list[tuple[int, int, int, int]], use_screen: bool = True) -> list[float]:
        if not boxes:
            return []
        resp = self._call(
            {
                "cmd": "ink_boxes",
                "hwnd": int(hwnd),
                "use_screen": bool(use_screen),
                "boxes": [[int(v) for v in b] for b in boxes],
            }
        )
        ratios = resp.get("ratios") or []
        if isinstance(ratios, (int, float)):
            ratios = [ratios]
        return [float(r) for r in ratios]

    def scan_grid(
        self,
        hwnd_grid: int,
        padroes_processo: list[str],
        padroes_alocado: list[str],
        limiar_tinta: float = 0.012,
        use_screen: bool = True,
        col_alocado_fallback: tuple[float, float] | None = None,
    ) -> GridScanResult:
        """Lê cabeçalhos e linhas visíveis da TspDxDBGrid em 3x, com fallback dedicado para a linha 0
        caso o retângulo pontilhado de foco oculte o primeiro CNJ no OCR da grade inteira."""
        width, height, lines = self.ocr_hwnd(hwnd_grid, scale=3, use_screen=use_screen)
        res = parse_grid_ocr(
            hwnd_grid=hwnd_grid,
            width=width,
            height=height,
            lines=lines,
            padroes_processo=padroes_processo,
            padroes_alocado=padroes_alocado,
            limiar_tinta=limiar_tinta,
            ink_fn=lambda boxes: self.ink_boxes(hwnd_grid, boxes, use_screen=use_screen),
        )

        # Fallback específico para a linha 0 (y=46..66): quando selecionada, o foco pontilhado
        # pode fazer o OCR da grade inteira pular a primeira linha.
        tem_linha0 = any(r.y_top < 62.0 for r in res.rows)
        if not tem_linha0 and res.col_processo is not None:
            crop_x = max(0, int(res.col_processo[0] - 2))
            crop_w = min(155, max(120, width - crop_x))
            _, _, r0_lines = self.ocr_hwnd(
                hwnd_grid, crop=(crop_x, 45, crop_w, 22), scale=3, use_screen=use_screen
            )
            cnj0 = extrair_cnj(" ".join(ln.text for ln in r0_lines))
            if cnj0 and all(r.cnj != cnj0 for r in res.rows):
                aloc_txt0 = ""
                ratio0 = 0.0
                vazio0 = False
                if res.col_alocado is not None:
                    palavras_aloc0 = [
                        w
                        for ln in lines
                        for w in ln.words
                        if res.col_alocado[0] <= w.cx <= res.col_alocado[1] and 45.0 <= w.cy <= 64.0
                    ]
                    palavras_aloc0.sort(key=lambda w: w.x)
                    aloc_txt0 = " ".join(w.text for w in palavras_aloc0).strip()
                    ratios0 = self.ink_boxes(
                        hwnd_grid,
                        [(int(res.col_alocado[0]), 48, int(res.col_alocado[1]), 61)],
                        use_screen=use_screen,
                    )
                    ratio0 = ratios0[0] if ratios0 else 0.0
                    vazio0 = (len(aloc_txt0) == 0) and (ratio0 < limiar_tinta)
                row0 = GridRow(
                    cnj=cnj0,
                    y_top=49.0,
                    y_bottom=60.0,
                    y_center=54.5,
                    x_processo=crop_x + 65.0,
                    alocado_texto=aloc_txt0,
                    ink_ratio=ratio0,
                    alocado_vazio=vazio0,
                )
                res.rows.insert(0, row0)

        # Fallback dedicado no recorte do cabeçalho (55px em 3x) ANTES de qualquer rolagem horizontal:
        # em grades largas e densas (ex.: Concluso para Despacho), o OCR da grade inteira pode omitir
        # 'Alocado para' mesmo quando a coluna já está totalmente visível na tela.
        if res.col_alocado is None and res.rows:
            col_aloc_hdr, hdrs_crop, rows_atualizadas = self.detectar_coluna_alocado_e_avaliar(
                hwnd_grid=hwnd_grid,
                rows_fase1=res.rows,
                padroes_alocado=padroes_alocado,
                limiar_tinta=limiar_tinta,
                use_screen=use_screen,
            )
            if col_aloc_hdr is not None:
                res.col_alocado = col_aloc_hdr
                res.rows = rows_atualizadas
                for h in hdrs_crop:
                    if h not in res.raw_headers:
                        res.raw_headers.append(h)

        # Se ainda não detectou no cabeçalho mas já conhecemos a faixa X exata da coluna nesta
        # mesma fila/largura de grade (ex.: página 2 após pagedown vertical), reutiliza-a!
        if res.col_alocado is None and col_alocado_fallback is not None and res.rows:
            x1, x2 = col_alocado_fallback
            boxes = [
                (int(x1), int(max(0, r.y_top - 2)), int(x2), int(min(height, r.y_bottom + 2)))
                for r in res.rows
            ]
            ratios = self.ink_boxes(hwnd_grid, boxes, use_screen=use_screen)
            atualizadas: list[GridRow] = []
            for idx, r in enumerate(res.rows):
                palavras_cel = [
                    w
                    for ln in lines
                    for w in ln.words
                    if x1 <= w.cx <= x2 and (r.y_top - 4) <= w.cy <= (r.y_bottom + 4)
                ]
                palavras_cel.sort(key=lambda w: w.x)
                txt_aloc = " ".join(w.text for w in palavras_cel).strip()
                ratio = ratios[idx] if idx < len(ratios) else 0.0
                vazio = (len(txt_aloc) == 0) and (ratio < limiar_tinta)
                atualizadas.append(
                    GridRow(
                        cnj=r.cnj,
                        y_top=r.y_top,
                        y_bottom=r.y_bottom,
                        y_center=r.y_center,
                        x_processo=r.x_processo,
                        alocado_texto=txt_aloc,
                        ink_ratio=ratio,
                        alocado_vazio=vazio,
                    )
                )
            res.col_alocado = col_alocado_fallback
            res.rows = atualizadas

        return res

    def detectar_coluna_alocado_e_avaliar(
        self,
        hwnd_grid: int,
        rows_fase1: list[GridRow],
        padroes_alocado: list[str],
        limiar_tinta: float = 0.012,
        use_screen: bool = True,
    ) -> tuple[tuple[float, float] | None, list[str], list[GridRow]]:
        """Fase 2 (ou fallback dedicado): usa recorte do cabeçalho (0..55px em 3x) para localizar 'Alocado para'
        e avalia texto OCR + tinta em cada faixa Y capturada na Fase 1."""
        width, _, hdr_lines = self.ocr_hwnd(
            hwnd_grid, crop=(0, 0, 4000, 55), scale=3, use_screen=use_screen
        )
        # Mantém margem de 55px para o Windows OCR ler perfeitamente, mas descarta a barra superior
        # "Arraste um cabeçalho de coluna aqui..." (y < 20) antes de localizar as colunas.
        hdr_lines_filtradas = [ln for ln in hdr_lines if ln.y >= 20.0]
        col_aloc, raw_headers = localizar_coluna_cabecalho_crop(
            hdr_lines_filtradas or hdr_lines, width, padroes_alocado
        )
        if col_aloc is None:
            return None, raw_headers, rows_fase1

        _, height, body_lines = self.ocr_hwnd(hwnd_grid, scale=2, use_screen=use_screen)
        palavras = [w for ln in body_lines for w in ln.words]
        boxes = [
            (int(col_aloc[0]), int(max(0, r.y_top - 1)), int(col_aloc[1]), int(min(height, r.y_bottom + 1)))
            for r in rows_fase1
        ]
        ratios = self.ink_boxes(hwnd_grid, boxes, use_screen=use_screen) if boxes else []

        atualizadas: list[GridRow] = []
        for idx, r in enumerate(rows_fase1):
            palavras_celula = [
                w
                for w in palavras
                if col_aloc[0] <= w.cx <= col_aloc[1] and (r.y_top - 4.0) <= w.cy <= (r.y_bottom + 4.0)
            ]
            palavras_celula.sort(key=lambda w: w.x)
            aloc_txt = " ".join(w.text for w in palavras_celula).strip()
            ratio = ratios[idx] if idx < len(ratios) else 0.0
            vazio = (len(aloc_txt) == 0) and (ratio < limiar_tinta)
            atualizadas.append(
                GridRow(
                    cnj=r.cnj,
                    y_top=r.y_top,
                    y_bottom=r.y_bottom,
                    y_center=r.y_center,
                    x_processo=r.x_processo,
                    alocado_texto=aloc_txt,
                    ink_ratio=ratio,
                    alocado_vazio=vazio,
                )
            )
        return col_aloc, raw_headers, atualizadas


def localizar_coluna_cabecalho_crop(
    hdr_lines: list[OcrLine],
    width: int,
    padroes_alvo: list[str],
) -> tuple[tuple[float, float] | None, list[str]]:
    """Localiza o intervalo horizontal (x1, x2) da coluna alvo no recorte dedicado do cabeçalho."""
    palavras = sorted([w for ln in hdr_lines for w in ln.words], key=lambda w: w.x)
    raw_headers = [w.text for w in palavras]
    if not palavras:
        return None, raw_headers

    alvos_base = set()
    for p in padroes_alvo:
        parts = normalizar_texto(p).split()
        if parts:
            alvos_base.add(parts[0])
            if len(parts[0]) >= 5:
                alvos_base.add(parts[0][1:])

    for idx, wd in enumerate(palavras):
        wnorm = normalizar_texto(wd.text)
        if any(a and a in wnorm for a in alvos_base):
            x_left = wd.x
            x_end = wd.x2
            j = idx + 1
            if j < len(palavras) and normalizar_texto(palavras[j].text) == "para":
                x_end = palavras[j].x2
                j += 1
            # A coluna seguinte no SAJ (ex: 'Tarjas') possui ícones/borda ~24-28px à esquerda do título.
            # Como os nomes em 'Alocado para' são alinhados à esquerda a partir de x_left,
            # recuamos 28px antes do próximo título para nunca invadir ícones da coluna vizinha.
            x_right = min(float(width - 18), x_end + 25.0)
            for k in range(j, len(palavras)):
                knorm = normalizar_texto(palavras[k].text)
                if sum(ch.isalpha() for ch in knorm) >= 4:
                    limite_vizinho = palavras[k].x - 28.0
                    x_right = max(x_left + 48.0, min(x_end + 25.0, limite_vizinho))
                    break
            return (x_left, x_right), raw_headers
    return None, raw_headers


def _agrupar_palavras_por_faixa_y(lines: list[OcrLine], tolerancia_y: float = 7.0) -> list[list[OcrWord]]:
    palavras = [w for ln in lines for w in ln.words]
    palavras.sort(key=lambda w: (w.cy, w.x))
    faixas: list[list[OcrWord]] = []
    for w in palavras:
        if not faixas:
            faixas.append([w])
            continue
        media_y = sum(p.cy for p in faixas[-1]) / len(faixas[-1])
        if abs(w.cy - media_y) <= tolerancia_y:
            faixas[-1].append(w)
        else:
            faixas.append([w])
    for f in faixas:
        f.sort(key=lambda w: w.x)
    return faixas


def _agrupar_frases_na_linha(palavras: list[OcrWord], gap_max: float = 16.0) -> list[tuple[str, float, float]]:
    """Agrupa palavras próximas horizontalmente em rótulos de coluna (ex: 'Alocado' + 'para')."""
    if not palavras:
        return []
    grupos: list[list[OcrWord]] = [[palavras[0]]]
    for w in palavras[1:]:
        anterior = grupos[-1][-1]
        if (w.x - anterior.x2) <= gap_max:
            grupos[-1].append(w)
        else:
            grupos.append([w])
    return [(" ".join(p.text for p in g), g[0].x, g[-1].x2) for g in grupos]


def parse_grid_ocr(
    hwnd_grid: int,
    width: int,
    height: int,
    lines: list[OcrLine],
    padroes_processo: list[str],
    padroes_alocado: list[str],
    limiar_tinta: float = 0.012,
    ink_fn: Any = None,
) -> GridScanResult:
    """Interpreta os resultados de OCR de uma TspDxDBGrid em cabeçalhos e linhas estruturadas."""
    faixas = _agrupar_palavras_por_faixa_y(lines, tolerancia_y=7.0)
    padroes_proc_norm = [normalizar_texto(p) for p in padroes_processo]
    padroes_aloc_norm = [normalizar_texto(p) for p in padroes_alocado]

    header_y: float | None = None
    col_processo: tuple[float, float] | None = None
    col_alocado: tuple[float, float] | None = None
    raw_headers: list[str] = []

    # 1. Localiza a faixa de cabeçalhos (primeiros 80px verticais da grade, abaixo da barra de agrupamento)
    for faixa in faixas:
        y_med = sum(w.cy for w in faixa) / len(faixa)
        if y_med > 85:
            break
        texto_linha = normalizar_texto(" ".join(w.text for w in faixa))
        if "arraste um cabecalho" in texto_linha or "agrupar pela coluna" in texto_linha:
            continue
        frases = _agrupar_frases_na_linha(faixa, gap_max=16.0)
        achou_proc = any(any(p in normalizar_texto(txt) for p in padroes_proc_norm) for txt, _, _ in frases)
        achou_aloc = any(any(p in normalizar_texto(txt) for p in padroes_aloc_norm) for txt, _, _ in frases)
        if achou_proc or achou_aloc:
            header_y = max(w.y2 for w in faixa)
            raw_headers = [txt for txt, _, _ in frases]
            for idx, (txt, x1, x2) in enumerate(frases):
                tnorm = normalizar_texto(txt)
                # Estima limite direito da coluna até o início da próxima coluna (com margem)
                prox_x1 = frases[idx + 1][1] - 6.0 if idx + 1 < len(frases) else float(width - 18)
                ant_x2 = frases[idx - 1][2] + 6.0 if idx > 0 else 0.0
                col_left = max(ant_x2, x1 - 10.0)
                col_right = max(x2 + 12.0, prox_x1)
                if col_processo is None and any(p in tnorm for p in padroes_proc_norm):
                    col_processo = (col_left, col_right)
            # Para 'Alocado para', usa o localizador por palavra (evita agrupar com 'Entrada' à esquerda ou 'Tarjas' à direita)
            col_aloc_exato, _ = localizar_coluna_cabecalho_crop(
                [OcrLine(" ".join(w.text for w in faixa), faixa[0].x, faixa[0].y, faixa[-1].x2 - faixa[0].x, faixa[0].h, faixa)],
                width,
                padroes_alocado,
            )
            if col_aloc_exato is not None:
                col_alocado = col_aloc_exato
            break

    # 2. Percorre linhas de dados abaixo do cabeçalho
    limite_y = (header_y + 2.0) if header_y is not None else 42.0
    candidatos: list[tuple[str, float, float, float, float, str]] = []
    for faixa in faixas:
        y_top = min(w.y for w in faixa)
        y_bot = max(w.y2 for w in faixa)
        y_med = (y_top + y_bot) / 2.0
        if y_med <= limite_y:
            continue

        # Extrai número CNJ preferencialmente das palavras na coluna Processo (ou da linha toda)
        if col_processo:
            palavras_proc = [
                w for w in faixa if (col_processo[0] - 25) <= w.cx <= (col_processo[1] + 25)
            ]
            cnj = extrair_cnj(" ".join(w.text for w in palavras_proc))
            x_proc = sum(w.cx for w in palavras_proc) / len(palavras_proc) if palavras_proc else col_processo[0] + 40
        else:
            cnj = None
            x_proc = faixa[0].cx

        if not cnj:
            cnj = extrair_cnj(" ".join(w.text for w in faixa))
            if not cnj:
                continue

        alocado_texto = ""
        if col_alocado:
            palavras_aloc = [
                w for w in faixa if col_alocado[0] <= w.cx <= col_alocado[1]
            ]
            alocado_texto = " ".join(w.text for w in palavras_aloc).strip()

        candidatos.append((cnj, y_top, y_bot, y_med, x_proc, alocado_texto))

    # 3. Medição de tinta (pixels de texto) dentro da célula "Alocado para" de cada linha
    ink_ratios = [0.0] * len(candidatos)
    if col_alocado and candidatos and ink_fn is not None:
        boxes = [
            (int(col_alocado[0]), int(max(0, y_top - 2)), int(col_alocado[1]), int(min(height, y_bot + 2)))
            for (_, y_top, y_bot, _, _, _) in candidatos
        ]
        try:
            ink_ratios = ink_fn(boxes)
        except Exception as exc:
            logger.debug("Falha ao medir tinta de células: %s", exc)

    rows: list[GridRow] = []
    for idx, (cnj, y_top, y_bot, y_med, x_proc, alocado_txt) in enumerate(candidatos):
        ratio = ink_ratios[idx] if idx < len(ink_ratios) else 0.0
        # Considera vazio somente se a coluna 'Alocado para' foi detectada,
        # NÃO houver texto OCR na coluna E a taxa de tinta for abaixo do limiar
        vazio = (col_alocado is not None) and (len(alocado_txt) == 0) and (ratio < limiar_tinta)
        rows.append(
            GridRow(
                cnj=cnj,
                y_top=y_top,
                y_bottom=y_bot,
                y_center=y_med,
                x_processo=x_proc,
                alocado_texto=alocado_txt,
                ink_ratio=ratio,
                alocado_vazio=vazio,
            )
        )

    return GridScanResult(
        width=width,
        height=height,
        header_y=header_y,
        col_processo=col_processo,
        col_alocado=col_alocado,
        rows=rows,
        raw_headers=raw_headers,
    )
