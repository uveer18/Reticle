"""Sony Camera Remote API (ScalarWebAPI) protocol and discovery layer.

Modules:
* ``rpc``        - minimal single-attempt JSON-RPC client over HTTP
* ``sony``       - Sony ScalarWebAPI method adapter and capability model
* ``events``     - ``getEvent`` flattening and long-poll stream utilities
* ``ssdp``       - multi-interface SSDP M-SEARCH discovery
* ``descriptor`` - UPnP device descriptor XML parser
* ``net``        - local interface enumeration for SSDP discovery
"""
