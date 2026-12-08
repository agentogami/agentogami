"""Fixed renderer broker entrypoint; control is never mounted into its worker."""
import asyncio
from agentogami.adapters.renderer_broker import main

if __name__ == "__main__":
    asyncio.run(main())
