# Crunch Updater Server

This service serves the files needed to install and update crunch with a single command.

## Quick Start

From the `updater/` directory:

```bash
docker compose up -d --build
```

## Installation

### macOS/Linux

```bash
curl -fsSL http://localhost:8090/install.sh | CRUNCH_KEY=crk-... bash
```

### Windows

```powershell
$env:CRUNCH_KEY='crk-...'; irm http://localhost:8090/install.ps1 | iex
```

## Updating

Users can update crunch with:

```bash
crunch upgrade
```

## Deployment

To deploy a new version, simply rebuild the container:

```bash
server/scripts/deploy.sh
```

This will rebuild and redeploy the updater service.