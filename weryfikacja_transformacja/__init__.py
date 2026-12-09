def classFactory(iface):
    from .plugin import NmtKronEvrfPlugin

    return NmtKronEvrfPlugin(iface)
