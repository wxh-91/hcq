import asyncio
import httpx
import dz

async def main():
    transport = httpx.ASGITransport(app=dz._sandbox_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/agent/tasks")
        print("TASKS", r.status_code, r.text[:300])
        r = await client.get("/api/agent/state")
        print("STATE", r.status_code, r.text[:300])

asyncio.run(main())
