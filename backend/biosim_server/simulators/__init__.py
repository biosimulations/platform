"""Platform-owned BioSimulators registry contract, service and router.

Deliberately empty of imports, like the sibling packages: re-exporting the router
here made ``import biosim_server.simulators.models`` fail as a first import
(package -> router -> dependencies -> biosim_runs -> dependencies). Import the
submodules directly; ``api/main.py`` imports ``biosim_server.simulators.router``.
"""
