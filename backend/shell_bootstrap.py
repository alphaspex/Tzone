"""Production entrypoint that installs the optional shell API before serving."""
import server
from shell_extension import install

install(server)
server.main()
