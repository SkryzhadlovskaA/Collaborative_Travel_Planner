# Collaborative_Travel_Planner "KOMPASS"

A collaborative trip board for exchange students: create a group, propose cities, trains and stays, vote, keep one shared itinerary, and chat.

This is a course prototype. It shows microservices, HTTP vs events, WebSockets, eventual consistency, and graceful degradation.

## Run

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/), start it, then from this folder:

```powershell
docker compose up --build
```

Open **http://localhost:8080**

| Email | Password |

| `anna@erasmus.test` | `kompass` |
| `ben@erasmus.test` | `kompass` |

Use two browser windows (or one private window) so Anna and Ben can vote together.

Stop with `Ctrl+C`, or `docker compose down`.

You do not need to install Python, PostgreSQL, or RabbitMQ on the host.

## Demo path

1. Sign in as Anna, create a group (e.g. `Prague weekend`), copy the invite code.
2. Sign in as Ben, join with that code.
3. Propose a destination; both vote **Yes**. The item appears on the route a moment later (`vote.completed` → itinerary service).
4. Chat. Header pills show which services are up.

## Failure checks

Keep http://localhost:8080 open, then in another terminal:

```powershell
docker compose stop chat-service
```

Chat goes red; propose and vote still work. Start it again with `docker compose start chat-service`.

```powershell
docker compose restart vote-service
```

## Layout

```
Browser → Nginx :8080
           ├── user-service        login / JWT
           ├── group-service       groups, invite codes
           ├── itinerary-service   proposals + route
           ├── vote-service        majority; publishes vote.completed
           └── chat-service        WebSocket (non-critical)
                 PostgreSQL + RabbitMQ
```

```
docker-compose.yml
Dockerfile.service
frontend/                 UI
nginx/                    reverse proxy
services/                 five FastAPI apps
shared/kompass_shared/    config, JWT, events, HTTP clients
```
