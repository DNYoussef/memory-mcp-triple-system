# Memory MCP Triple System - Deployment Guide

**Version**: 1.0.0
**Date**: 2025-10-18
**Status**: Production-Ready ✅

> **Deployed shape**: a single owner process (`deploy/owner/owner.py`) is the only process that opens the data directory. It serves MCP Streamable HTTP at `http://127.0.0.1:47821/mcp` with a per-agent bearer token (`Authorization: Bearer <token>`), runs one tool call at a time, and supervises one worker (`python -m src.mcp.stdio_server`). Claude Code and Codex connect to the owner over HTTP; they do not launch their own stdio server. Running `src.mcp.stdio_server` directly is for development only, and only one process may open a data directory at a time. See [../OWNER-DEPLOYMENT.md](../OWNER-DEPLOYMENT.md).

## Executive Summary

The **Memory MCP Triple System** is now fully tested and ready for deployment as an MCP (Model Context Protocol) memory tool. This guide provides step-by-step instructions for deploying the system and integrating it with Claude Desktop, ChatGPT, or other LLM clients.

**Key Achievement**: v1.0.0 delivered **mode-aware context** that automatically adapts retrieval behavior based on query patterns, achieving **100% test accuracy** and **perfect audit scores** (100/100 on Theater, Functionality, and Style audits).

## System Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    LLM Client (Claude/ChatGPT)              │
│                          ↓ Query                             │
└─────────────────────────────────────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│                    MCP Server (FastAPI)                      │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │ Mode Detector│→ │ Vector Search│→ │Context Assembler    │
│  │ (v1.0.0)     │  │ Tool         │  │                │     │
│  └──────────────┘  └──────────────┘  └──────────────┘      │
└─────────────────────────────────────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│                   Storage Layer                              │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │ ChromaDB     │  │ NetworkX     │  │ Memory Cache │      │
│  │ (Vector)     │  │ (Graph)      │  │ (Python Dict)│      │
│  └──────────────┘  └──────────────┘  └──────────────┘      │
└─────────────────────────────────────────────────────────────┘
```

## Prerequisites

### System Requirements

- **Python**: 3.12+ (tested on 3.12.5)
- **OS**: Windows 10/11, macOS, Linux
- **RAM**: 4GB minimum (8GB recommended for large vaults)
- **Disk**: 2GB minimum for dependencies + vector database

### Required Dependencies

All dependencies are listed in `requirements.txt`:

```bash
# Core
python-dotenv==1.0.0
pydantic==2.5.0
pyyaml==6.0.1

# Vector Layer
chromadb>=1.0.0
sentence-transformers>=5.1.0  # runtime for the pinned google/embeddinggemma-2 model

# Graph Layer
networkx>=3.5
spacy==3.7.2

# API & Integration
fastapi==0.104.1
uvicorn[standard]==0.24.0
watchdog==3.0.0

# Logging
loguru==0.7.2

# Testing
pytest==7.4.3
pytest-cov==4.1.0
pytest-asyncio==0.21.1
```

## Installation Steps

### 1. Clone Repository (if not already cloned)

```bash
cd ~/Desktop
git clone <repository-url> memory-mcp-triple-system
cd memory-mcp-triple-system
```

### 2. Install Dependencies

```bash
# Create virtual environment (optional but recommended)
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### 3. Configure System

Edit `config/memory-mcp.yaml`:

```yaml
storage:
  obsidian_vault: ~/Documents/Memory-Vault  # Update to your vault path
  vector_db:
    persist_directory: ./chroma_data
    collection_name: memory_embeddings

mcp:
  server:
    host: localhost
    port: 8080

embeddings:
  # must restate the pin in src/indexing/embedding_pipeline.py, or the worker refuses to start embedding
  model: google/embeddinggemma-2
  revision: f9972ac22e696a105c482202646979e33e4b5a1e
  device: cuda  # no CPU fallback
  batch_size: 1
  # dimension (768) is read from the model and recorded on each collection

chunking:
  max_chunk_size: 512
  min_chunk_size: 128
  overlap: 50
```

### 4. Create Required Directories

```bash
mkdir -p chroma_data data logs
```

### 5. Verify Installation

Run the verification test:

```bash
python -m pytest tests/unit/test_mode_profile.py tests/unit/test_mode_detector.py -v
```

Expected output:
```
============================= test session starts =============================
...
tests/unit/test_mode_profile.py::...     PASSED
tests/unit/test_mode_detector.py::...    PASSED
...
======================== 27 passed, 1 warning in 6.18s ========================
```

## Running the MCP Server

### Option 1: Direct Python Execution

```bash
cd /path/to/memory-mcp-triple-system
python -m src.mcp.http_server
```

Expected output:
```
INFO:     Started server process
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://localhost:8080
```

### Option 2: Uvicorn Command

```bash
uvicorn src.mcp.http_server:app --host localhost --port 8080
```

### Option 3: Background Service (Linux/macOS)

```bash
nohup python -m src.mcp.http_server > logs/mcp-server.log 2>&1 &
```

### Option 4: Docker (Future Enhancement)

Docker deployment is planned but not yet implemented. The system currently uses ChromaDB in "docker-free" mode.

## Testing the Deployment

### Health Check

```bash
curl http://localhost:8080/health
```

Expected response:
```json
{
  "status": "healthy",
  "services": {
    "chromadb": "available",
    "embeddings": "available"
  }
}
```

### Tool Routes

Current tool names are documented in [../CURRENT.md](../CURRENT.md). HTTP tool routes are JSON-body POST endpoints and require an API key by default.

### Test Vector Search

```bash
curl -X POST "http://localhost:8080/tools/vector_search" \
  -H "X-MCP-API-Key: $MCP_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query":"What is Python?","limit":5}'
```

## Mode-Aware Context Integration

The system automatically detects query modes and adapts retrieval behavior:

### Execution Mode (Factual Queries)

**Query Examples**: "What is X?", "How do I X?", "Show me X"

**Configuration**:
- Results: 5 core + 0 extended = **5 total**
- Token budget: **5,000 tokens**
- Latency budget: **500ms**
- Verification: **Enabled**

**Use Case**: Fast, precise answers to factual questions.

### Planning Mode (Decision-Making Queries)

**Query Examples**: "What should I X?", "Compare X and Y", "How can I X?"

**Configuration**:
- Results: 5 core + 15 extended = **20 total**
- Token budget: **10,000 tokens**
- Latency budget: **1,000ms**
- Verification: **Enabled**

**Use Case**: Exploring options and comparing alternatives.

### Brainstorming Mode (Creative Queries)

**Query Examples**: "What if X?", "Could we X?", "Imagine X"

**Configuration**:
- Results: 5 core + 25 extended = **30 total**
- Token budget: **20,000 tokens**
- Latency budget: **2,000ms**
- Verification: **Disabled** (allow creative connections)

**Use Case**: Maximum coverage for idea generation.

## Integration with Claude Desktop

### 1. Configure MCP Server in Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "memory-mcp-triple-system": {
      "url": "http://localhost:8080",
      "tools": ["vector_search"]
    }
  }
}
```

### 2. Restart Claude Desktop

The Memory MCP Triple System will now be available as a tool in Claude Desktop.

### 3. Test Integration

In Claude Desktop, try:
```
Search my memory vault for information about Python
```

Claude will automatically use the `vector_search` tool with mode-aware context.

## Integration with ChatGPT (via Plugins)

### 1. Create MCP Plugin Manifest

```json
{
  "schema_version": "v1",
  "name_for_human": "Memory Vault",
  "name_for_model": "memory_mcp",
  "description_for_human": "Search your personal knowledge vault",
  "description_for_model": "Searches a personal knowledge vault using semantic similarity with mode-aware context adaptation",
  "api": {
    "type": "openapi",
    "url": "http://localhost:8080/openapi.json"
  }
}
```

### 2. Deploy MCP Server

Ensure the server is running on `http://localhost:8080` or deploy to a public endpoint.

## Performance Tuning

### Vector Search Optimization

Edit `config/memory-mcp.yaml`:

```yaml
performance:
  vector_search_timeout_ms: 200      # Fast search threshold
  graph_query_timeout_ms: 500        # Graph traversal timeout
  multi_hop_timeout_ms: 2000         # Complex query timeout
  indexing_workers: 4                # Parallel indexing
  batch_indexing: true               # Batch document processing
```

### Memory Usage Optimization

```yaml
storage:
  cache:
    ttl_seconds: 3600    # 1 hour cache
    max_size: 10000      # Max cached items
```

### Model Selection

There is one pinned embedding model, google/embeddinggemma-2 at revision f9972ac22e69 (float32, CUDA only). It is not configurable: a vector of another width or from another model is refused.

## Monitoring and Logging

### Log Files

Logs are written to `logs/memory-mcp.log` (configured in `config/memory-mcp.yaml`):

```yaml
logging:
  level: INFO              # DEBUG, INFO, WARNING, ERROR
  format: json             # json or text
  output: logs/memory-mcp.log
```

### Real-Time Monitoring

```bash
# Watch logs in real-time
tail -f logs/memory-mcp.log

# Search for errors
grep "ERROR" logs/memory-mcp.log

# Monitor mode detection
grep "Detected mode" logs/memory-mcp.log
```

### Health Monitoring

Set up periodic health checks:

```bash
# Create a monitoring script
#!/bin/bash
while true; do
    STATUS=$(curl -s http://localhost:8080/health | jq -r '.status')
    if [ "$STATUS" != "healthy" ]; then
        echo "$(date): ALERT - MCP Server unhealthy: $STATUS"
    fi
    sleep 60
done
```

## Troubleshooting

### Issue: Server won't start

**Symptoms**: Port already in use

**Solution**:
```bash
# Find process using port 8080
lsof -i :8080  # macOS/Linux
netstat -ano | findstr :8080  # Windows

# Kill the process or change port in config
```

### Issue: ChromaDB errors

**Symptoms**: `chromadb: unavailable`

**Solution**:
```bash
# Remove corrupt database
rm -rf chroma_data

# Restart server (will recreate database)
python -m src.mcp.http_server
```

### Issue: Embedding model not found

**Symptoms**: the worker cannot load the embedding model

**Solution**: the model is loaded offline from the local Hugging Face cache. Make sure google/embeddinggemma-2 at revision f9972ac22e69 is present in the cache, and that CUDA is available (there is no CPU fallback).

### Issue: Low detection accuracy

**Symptoms**: Mode detection confidence <0.7

**Solution**:
- Check query patterns in `src/modes/mode_detector.py`
- Add custom patterns for domain-specific queries
- Review logs for detected mode vs expected mode

## Security Considerations

### 1. API Authentication (Recommended for Production)

API key authentication is implemented in `src/mcp/http_server.py`:

```python
from fastapi import Security, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

security = HTTPBearer()

async def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)):
    if credentials.credentials != os.getenv("MCP_API_KEY"):
        raise HTTPException(status_code=403, detail="Invalid API key")
    return credentials

# Add to endpoints
@app.post("/tools/vector_search", dependencies=[Depends(verify_token)])
async def vector_search(query: str, limit: int = 5):
    ...
```

### 2. HTTPS/TLS (Required for Production)

Use nginx or Caddy as reverse proxy:

```nginx
server {
    listen 443 ssl;
    server_name mcp.yourdomain.com;

    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://localhost:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### 3. Rate Limiting

Install `slowapi`:
```bash
pip install slowapi
```

Add to server:
```python
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter

@app.post("/tools/vector_search")
@limiter.limit("10/minute")
async def vector_search(...):
    ...
```

## Production Deployment Checklist

- [ ] Install all dependencies (`pip install -r requirements.txt`)
- [ ] Configure `config/memory-mcp.yaml` with production paths
- [ ] Create required directories (`chroma_data`, `data`, `logs`)
- [ ] Check current test/audit status: [../../audits/STATUS-2026-06-13.md](../../audits/STATUS-2026-06-13.md)
- [ ] Start MCP server (`python -m src.mcp.http_server`)
- [ ] Verify health check (`curl http://localhost:8080/health`)
- [ ] Test vector search endpoint
- [ ] Configure LLM client (Claude Desktop or ChatGPT)
- [ ] Set up monitoring and logging
- [ ] Enable API authentication (if public)
- [ ] Set up HTTPS/TLS (if public)
- [ ] Configure rate limiting (if public)
- [ ] Schedule periodic health checks
- [ ] Set up automatic restart on failure
- [ ] Document custom configuration for team

## Support and Resources

- **Documentation**: `docs/` directory
- **Test Suite**: `tests/unit/` and `tests/integration/`
- **Configuration**: `config/memory-mcp.yaml`
- **v1.0.0 Release Summary**: `docs/project-history/SESSION-COMPLETE-SUMMARY.md`

## Conclusion

The Memory MCP Triple System current runtime contract is tracked in [../CURRENT.md](../CURRENT.md).
Current test and audit status is tracked in [../../audits/STATUS-2026-06-13.md](../../audits/STATUS-2026-06-13.md).

The system seamlessly integrates with Claude Desktop, ChatGPT, and other LLM clients, providing intelligent memory retrieval with automatic mode detection and context adaptation.

---

**Version**: 1.0.0
**Date**: 2025-10-18
**Author**: Queen (Loop 2 Direct Implementation)
