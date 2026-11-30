# Plain python GigE Vision examples

The file `gigev.py` contains a plain python implementation of a small part of
GigE Vision (GVCP), using nothing but the python standard library. It can:

- list devices on the network (`discovery`)
- (temporarily) change the IP configuration of a device (`forceip`)
- make the IP configuration persistent (`persist`, `set static`)
- read and write raw registers (`readreg`, `writereg`)
- read device information and read / write the user defined name and typed
  register values (`get`, `set`)

This script requires at least Python 3.8 to run.

## Examples

    gigev.py discovery
    gigev.py get info 192.168.0.10
    gigev.py get name 192.168.0.10
    gigev.py set name 192.168.0.10 my-camera
    gigev.py get uint32 192.168.0.10 0x0934
    gigev.py set float32 192.168.0.10 0x1000 1.5
    gigev.py set static 74:25:54:d6:a7:b7 192.168.0.10 255.255.255.0

`set static` selects the device from the discovery by its serial number or MAC. The
serial number a device reports over GVCP is limited to 16 characters, so devices
without a real serial number (`empty-<mac>`) can share it. In that case `set static`
changes nothing and lists the MACs of the matching devices, select the device by MAC then.

Run `gigev.py --help` or `gigev.py <command> --help` for all the options.
The top level commands can be abbreviated to a prefix, e.g. `gigev.py g info ...`.
