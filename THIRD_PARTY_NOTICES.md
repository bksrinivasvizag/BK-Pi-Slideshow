# Third-party notices

Pi Zero Slideshow is released under the MIT License (see [LICENSE](LICENSE)). It does not contain or ship any third-party code. `install.sh` installs the packages below from the Raspberry Pi OS (Debian) package repositories, and each keeps its own license. The MIT License of this project does not replace them.

- **Python 3 and its standard library** (Python Software Foundation License), https://www.python.org. The player itself uses only the standard library.
- **mpv** (GPL-2.0-or-later; LGPL-2.1-or-later for builds without GPL parts), https://mpv.io. Run as a separate program for the picture and background-music players and to make thumbnails. Its source is available from the Debian package sources.
- **rsync** (GPL-3.0-or-later), https://rsync.samba.org. Run as a separate program to copy pictures from a network share.
- **qrencode** (LGPL-2.1-or-later), https://fukuchi.org/works/qrencode/. Run as a separate program to draw the QR code on the control page.
- **iproute2** (GPL-2.0-or-later), https://wiki.linuxfoundation.org/networking/iproute2. Run as a separate program to read the network state.

Raspberry Pi OS and its other packages are licensed by their respective authors.
