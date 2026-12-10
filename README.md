# UpDown Suporte (RemoteSup)

Suporte remoto (estilo AnyDesk/TeamViewer) com 3 partes:

| Parte | Pasta | O que faz |
|---|---|---|
| **Servidor + Painel web** | `server/` | API, painel do administrador, relay entre agentes e técnicos |
| **App do usuário** (`UpDownSuporte.exe`) | `clients/agent.py` | Instalado no PC: compartilha tela, recebe mouse/teclado, chat, abre chamados, recebe arquivos. Roda como administrador e inicia sozinho no logon |
| **App do administrador** (`UpDownSuporteAdmin.exe`) | `clients/admin.py` | Acessa a máquina, responde chamados, envia arquivos, chat |

## 1. Servidor

```bash
cd server && npm install
ENROLL_KEY=uma-chave-secreta ADMIN_PASSWORD=senha-forte PORT=8080 npm start
```

Abra `http://SERVIDOR:8080` — login inicial `admin` / `ADMIN_PASSWORD` (padrão `admin`).
Em produção coloque atrás de um proxy HTTPS (nginx/Caddy) e use `https://` nos apps: o tráfego (tela, teclado) só é criptografado com HTTPS/WSS.

Teste: `npm test`.

## 2. Gerar os .exe

Automático: o workflow **Build Windows apps** (GitHub Actions) gera `UpDownSuporte.exe`, `UpDownSuporteAdmin.exe` e `config.json` como artefato.

Manual (no Windows):
```bat
pip install -r clients\requirements.txt pyinstaller
pyinstaller --onefile --noconsole --uac-admin --icon clients\assets\icon.ico --add-data "clients\assets;assets" --name UpDownSuporte clients\agent.py
pyinstaller --onefile --noconsole --icon clients\assets\icon.ico --add-data "clients\assets;assets" --name UpDownSuporteAdmin clients\admin.py
```

## 3. Instalar o agente no PC do usuário

Copie `UpDownSuporte.exe` + `config.json` para uma pasta (ex.: `C:\Program Files\RemoteSup`) e edite o `config.json`:
```json
{ "server": "https://suporte.suaempresa.com", "enrollKey": "uma-chave-secreta" }
```
Ao abrir (pede UAC uma vez) ele se registra no servidor e cria uma tarefa agendada para iniciar como administrador em todo logon.
A máquina aparece no painel → aba **Máquinas** → escolha o **usuário vinculado**.

## Fluxo

- **Painel**: cria usuários e administradores, vincula usuário ↔ máquina, vê dados das máquinas (SO, CPU, RAM, disco, IP, online), atende chamados (responder, status, responsável) e **direciona** uma máquina/chamado para o app de um técnico (abre um aviso "Conectar agora?" no app dele).
- **App admin**: lista de máquinas (duplo clique conecta), controle remoto com mouse/teclado, chat, envio de arquivo (vai para `Downloads\RemoteSup` do usuário), chamados (assumir, responder, fechar, conectar à máquina).
- **App usuário**: abas Início / Chat / Chamados. Quando um técnico conecta, aparece uma faixa vermelha e o botão **Encerrar acesso remoto**. Fechar a janela só minimiza.

## Identidade visual

Paleta UpDown (`#1b0688`, `#2100cf`, `#00bff2`, `#c16ffd`, `#01017a`) no painel (`server/public/index.html`) e nos apps (`clients/common.py`, função `brand`).
Símbolo em `server/public/favicon.svg` (favicon e logo do painel); ícone dos apps em `clients/assets/icon.png` / `icon.ico`.
Para usar os arquivos oficiais da marca, substitua esses três arquivos mantendo os nomes.

## Limitações conhecidas

- Somente o monitor principal; ~8 fps em JPEG (bom em rede local, pesado em internet lenta).
- Tela de UAC / Ctrl+Alt+Del (área de trabalho segura) não é capturada nem controlada — exigiria um serviço do Windows.
- Teclas mortas de acento (teclado ABNT) podem não funcionar no controle remoto; digite pelo chat ou use a área de transferência.
- Banco em `server/data.json` (arquivo único) — suficiente para algumas centenas de máquinas.
- Logins do painel ficam em memória: reiniciar o servidor desloga todos.
