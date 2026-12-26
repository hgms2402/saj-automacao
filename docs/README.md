# Automação SAJ/PG5 (TJAL) — Download Programado de Autos em PDF

Sistema em Python (zero dependências externas) para monitorar as 4 filas do **Fluxo de Trabalho** no **SAJ/PG5 Desktop**, filtrar processos com a coluna **`Alocado para`** vazia, ignorar processos já coletados em execuções anteriores e baixar os autos consolidados em PDF automaticamente (`F12` → `IMPRIMIR` → `SALVAR PDF`).

## Metas configuradas em `config.json`
| Fila | Meta por execução | Subpasta de saída |
| :--- | :---: | :--- |
| Concluso para Despacho | 20 | `01_Concluso_Despacho` |
| Concluso para Decisão Interlocutória | 10 | `02_Concluso_Decisao_Interlocutoria` |
| Concluso para Sentença | 10 | `03_Concluso_Sentenca` |
| Concluso - Urgente | 10 | `04_Concluso_Urgente` |

---

## Limites de segurança (Zero Credenciais) e estrutura de pastas

1. **Execução estritamente condicionada:** o software **só executa** se:
   * a **VPN FortiClient** (`vpn.tjal.jus.br`) já estiver conectada e alcançando o servidor interno do SAJ; **e**
   * o **SAJ/PG5** já estiver aberto, autenticado (sem tela de login) e com o **Fluxo de Trabalho** visível.
   * Caso contrário, o programa aborta imediatamente (códigos de saída `2` para VPN e `3` para SAJ) — **nunca** armazena, solicita ou digita senhas/tokens.
2. **Organização local dos PDFs (`PROCESSOS\<data>\<processo>\<processo>.pdf`):** ativada por padrão em `config.json` (`"organizar_por_data": true`, `"pasta_por_processo": true`):
   ```
   PROCESSOS\
   └── 2026-12-24\
       ├── 0700001-11.2026.8.02.0046\
       │   └── 0700001-11.2026.8.02.0046.pdf
       └── 0703364-56.2026.8.02.0046\
           └── 0703364-56.2026.8.02.0046.pdf
   ```
3. **Dica importante de estabilidade na grade:** deixe a coluna **`Alocado para`** visível na tela (idealmente arrastada logo ao lado da coluna **`Processo`**) e salve esse estilo de grade no SAJ. O sistema maximiza a janela principal do SAJ automaticamente, mas manter `Alocado para` à esquerda garante leitura instantânea em qualquer resolução.

---

## Passo a passo de validação neste PC

Abra o PowerShell na pasta `c:\Users\iagov\Documents\Teste\saj_automacao`:

### 1. Diagnóstico somente-leitura (não clica em nada)
```powershell
python main.py --diagnostico
```
Verifica se a VPN está ativa, se o servidor interno do SAJ responde, quais filas estão visíveis na árvore e se as colunas `Processo` e `Alocado para` foram detectadas.

### 2. Calibração rápida (20 segundos — fazer uma única vez)
```powershell
python main.py --calibrar
```
Grava as posições **relativas às janelas** dos botões **IMPRIMIR** (em Visualização de Autos) e **SALVAR PDF** (na Tela de Impressão), além da classe exata da tela de impressão.

### 3. Simulação segura (`--dry-run`, não baixa PDFs)
```powershell
python main.py --dry-run
```
Percorre as 4 filas, aplica o filtro de `Alocado para` vazio e mostra exatamente quantos processos seriam selecionados em cada fila.

### 4. Teste real em uma única fila
```powershell
python main.py --executar --fila concluso_urgente
```

### 5. Execução completa (todas as 4 filas: 20/10/10/10)
```powershell
python main.py --executar
```

### 6. Fase 2 — Gerar `providencia.pdf` via IA (Gemini / OpenAI)
Defina a chave da API na variável de ambiente do Windows (nunca salva em `config.json`):
```powershell
# Sessão atual:
$env:GEMINI_API_KEY = "SUA_CHAVE_AQUI"

# Ou permanente para o usuário do Windows:
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "SUA_CHAVE_AQUI", "User")
```
*(Para usar OpenAI em vez de Gemini, altere `"provedor": "openai"`, `"modelo": "gpt-4.1-mini"` e `"var_ambiente_chave": "OPENAI_API_KEY"` em `config.json`.)*

Comandos da Fase 2:
```powershell
# Listar processos com PDF que ainda NÃO possuem providencia.pdf (sem chamar a API):
python main.py --dry-run-providencias

# Gerar providencia.pdf para todos os pendentes (não precisa de VPN nem SAJ aberto):
python main.py --gerar-providencias

# Ou rodar Fase 1 (SAJ) + Fase 2 (IA) encadeadas:
python main.py --executar --com-providencias
```

### 7. Consultar histórico e exportar CSV
```powershell
python main.py --status
python main.py --exportar-csv relatorio_baixados.csv
```

---

## Agendamento automático (X vezes ao dia)
Para agendar execuções diárias no Agendador de Tarefas do Windows (exemplo: 08:30, 13:30 e 17:30):
```powershell
.\scripts\setup_agendador.ps1 -Horarios @("08:30","13:30","17:30") -AcordarComputador
```
Para remover a tarefa agendada:
```powershell
.\scripts\setup_agendador.ps1 -Remover
```

---

## Rodando com o seu computador pessoal desligado
Consulte o guia dedicado em [GUIA_VM_NUVEM.md](GUIA_VM_NUVEM.md).
