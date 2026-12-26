# Guia: Como Rodar a Automação com seu Computador Pessoal Desligado (VM Windows na Nuvem)

Como o fluxo completo depende do aplicativo Desktop Windows **`SAJPG5APP.exe`** (o acesso às 4 filas e à coluna *Alocado para* não existe via portal web), a forma mais prática e confiável de manter **o seu computador pessoal desligado** é migrar esta mesma pasta `saj_automacao` para uma **Máquina Virtual (VM) Windows na Nuvem** ou um **Mini-PC dedicado**.

---

## 1. Arquitetura recomendada na Nuvem

```
[VM Windows na Nuvem (Azure / AWS / VPS)]
  ├── FortiClient VPN (conectado em vpn.tjal.jus.br)
  ├── SAJ/PG5 VPN (aberto na sessão gráfica ativa)
  ├── saj_automacao (Python + Agendador do Windows X vezes/dia)
  └── Sincronizador (Google Drive for Desktop ou OneDrive)
          │
          ▼ (PDFs sincronizados automaticamente)
  [Seu PC pessoal / Celular / Tablet — mesmo com seu PC desligado]
```

### Especificação mínima da VM Windows
* **Sistema:** Windows 10/11 Pro ou Windows Server 2022 (com Desktop Experience e pacote de idioma `pt-BR` instalado para o `Windows.Media.Ocr`).
* **Recursos:** 2 vCPUs, 4 GB a 8 GB de RAM, 60 GB SSD (suficiente para o SAJ/PG5 + PDFs).
* **Provedores comuns:** Azure Virtual Machines (`B2ms`), AWS EC2 (`t3.medium`), Oracle Cloud ou VPS Windows dedicada no Brasil (menor latência até o TJAL em Alagoas).

---

## 2. Política de Zero Credenciais (VPN + SAJ já abertos)

O software foi construído para **nunca armazenar nem digitar senhas ou tokens** — ele só inicia uma rodada se **a VPN já estiver conectada** e **o SAJ/PG5 já estiver aberto e autenticado** na sessão:

1. **Zero acesso a senhas:** nem o `config.json` nem qualquer script contém usuário, senha ou código de login.
2. **Como operar X vezes ao dia sem intervenção constante:**
   * **Manter a sessão ativa na VM:** Ao iniciar o expediente (ou uma vez ao dia), você acessa a VM por RDP/RustDesk/AnyDesk, conecta o FortiClient com usuário, senha e token adicional, e deixa o SAJ/PG5 aberto no **Fluxo de Trabalho**. Enquanto a sessão permanecer ativa, o agendador executa o robô **X vezes automaticamente** com seu PC pessoal desligado.
   * **Aborto seguro + alerta se cair:** Se a VPN desconectar ou o SAJ fechar antes de uma rodada agendada, o sistema aborta imediatamente sem tentar abrir nenhum aplicativo de login e envia um aviso (Windows Toast ou `webhook_url` configurado no `config.json`).

---

## 3. Sessão gráfica ativa sem travar ao fechar o RDP

No Windows, se você simplesmente clicar no **X** da janela de Área de Trabalho Remota (RDP), o Windows **bloqueia a sessão** e congela a renderização gráfica (impedindo cliques e OCR no SAJ).

**Soluções seguras para manter a sessão gráfica ativa na VM:**
* **Opção 1 (mais simples):** Desconectar usando `tscon` via script `.bat` (como Administrador na VM), devolvendo a sessão para o console virtual sem bloquear:
  ```bat
  for /f "skip=1 tokens=3" %%s in ('query user %USERNAME%') do (
      %windir%\System32\tscon.exe %%s /dest:console
  )
  ```
* **Opção 2:** Usar acesso remoto que mantém o console físico ativo (ex.: **RustDesk**, **Chrome Remote Desktop**, **AnyDesk** ou console VNC do provedor de VPS).

---

## 4. Sincronização automática dos PDFs para a nuvem

1. Instale **Google Drive for Desktop** ou **OneDrive** na VM.
2. No `config.json`, aponte `"pasta_pdfs"` diretamente para a pasta sincronizada, por exemplo:
   ```json
   "pasta_pdfs": "G:\\Meu Drive\\SAJ_PDFs_Automaticos"
   ```
3. Assim que cada processo é salvo em PDF pelo SAJ, ele aparece automaticamente no seu Drive/OneDrive em poucos segundos.

---

## 5. Passo a passo de migração (depois de validar neste PC)

1. Copie a pasta `C:\SAJ VPN` (ou instale o pacote oficial SAJ/PG5 VPN do TJAL) na VM Windows.
2. Instale o **FortiClient VPN** e configure o perfil `vpn.tjal.jus.br`.
3. Instale **Python 3.12+** (ou 3.15) e o idioma **Português (Brasil)** no Windows da VM (para garantir `Windows.Media.Ocr` em `pt-BR`).
4. Copie toda a pasta `saj_automacao` para a VM e ajuste os caminhos em `config.json`.
5. Rode uma única vez na VM:
   ```powershell
   python main.py --diagnostico
   python main.py --calibrar
   python main.py --dry-run
   ```
6. Ative o agendamento com `.\scripts\setup_agendador.ps1 -Horarios @("08:30","13:30","17:30")`.
