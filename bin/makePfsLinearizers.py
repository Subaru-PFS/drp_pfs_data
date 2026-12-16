#!/usr/bin/env python
"""Write curated per-amp Spline linearizers for the visible CCDs.

Input, one file per CCD, ``<inputDir>/final3_<camera>.npz``; ``m<n>`` is the CCD of ``r<n>`` (medium
resolution), so its linearizer has the curves of ``r<n>`` and the identity of detector ``m<n>``:

- ``grid``: levels E [e-], shape ``(nLevel,)``, increasing.
- ``curve_f0.03``: ln g [%] per amp, shape ``(8, nLevel)``, NaN where unmeasured. The observed level is
  E g(E), with E in e- of the camera gains, and ln g = 0 at the first level of ``grid``, where the camera
  gains apply.

Output: ``curated/pfs/linearizer/<camera>/<validStart>.yaml``, an ip_isr ``Linearizer`` with ``linearityType``
``Spline`` and ``linearityUnits`` ``electron``: the nodes apply to images in e- of the camera gains, and gains
passed to ``applyLinearity`` are ignored. ln g is interpolated in ln E (PCHIP) onto `N_NODES` levels; the
nodes are the observed levels x and the values the correction x - x / g, which ``LinearizeSpline`` subtracts
from x. ln g is held at its first and last measured values outside the measured range; the nodes run from 0
to `TOP_ELECTRONS`, above saturation, because the spline input is clipped to the node range.

The curves are measured up to 30000 e-, the top of ``grid``, below saturation: above it the correction is
that of the top level, unmeasured. ``linearityTurnoff`` and ``linearityMaxSignal`` record that top level;
ip_isr's ``IsrTask`` does not use them.

Usage: makePfsLinearizers.py inputDir [camera ...]
"""
import argparse
import os

import numpy as np
from scipy.interpolate import PchipInterpolator

from lsst.ip.isr import Linearizer
from lsst.ip.isr.linearize import LinearizeSpline
from lsst.obs.pfs.loadCamera import loadCamera
import lsst.afw.image as afwImage

CAMERAS = ("b1", "b2", "b3", "b4", "r1", "r2", "r3", "r4", "m1", "m2", "m3", "m4")
CURVE = "curve_f0.03"
VALID_START = "2021-01-01T00:00:00"
LOW_ELECTRONS = (5.0, 15.0, 30.0)  # nodes below the measured range [e-]
TOP_ELECTRONS = (40000.0, 60000.0, 100000.0, 150000.0)  # nodes above the measured range [e-]
CHECK_LEVEL = 300.0  # [e-]
N_NODES = 800  # nodes over the measured range
CHECK_TOLERANCE = 1e-5  # largest relative error of the Spline against the curve above CHECK_LEVEL


def interpolant(grid, lnG):
    """ln g [%] as a function of ln E over the measured range, and that range [e-]."""
    ok = np.isfinite(lnG)
    return PchipInterpolator(np.log(grid[ok]), lnG[ok]), grid[ok][0], grid[ok][-1]


def nodes(grid, lnG):
    """Spline nodes of one amp.

    Parameters
    ----------
    grid : `numpy.ndarray`, shape ``(nLevel,)``
        Levels E [e-].
    lnG : `numpy.ndarray`, shape ``(nLevel,)``
        ln g(E) [%], NaN where unmeasured.

    Returns
    -------
    centers, values : `numpy.ndarray`
        Observed levels x and corrections x - x / g [e-], starting at (0, 0).
    """
    curve, low, high = interpolant(grid, lnG)
    measured = np.exp(np.linspace(np.log(low), np.log(high), N_NODES))
    E = np.concatenate([LOW_ELECTRONS, measured, TOP_ELECTRONS])
    g = np.exp(curve(np.log(np.clip(E, low, high))) / 100)
    x = E * g
    return np.concatenate([[0.0], x]), np.concatenate([[0.0], x - x / g])


def check(centers, values, grid, lnG):
    """Relative error of `LinearizeSpline` against E over the measured levels.

    Returns
    -------
    above, everywhere : `float`
        Largest error above `CHECK_LEVEL`, and over the whole measured range.
    """
    curve, low, high = interpolant(grid, lnG)
    E = np.exp(np.linspace(np.log(low), np.log(high), 5000))
    g = np.exp(curve(np.log(E)) / 100)
    image = afwImage.ImageD(len(E), 1)
    image.array[0, :] = E * g
    LinearizeSpline()(image, coeffs=np.concatenate([centers, values]), gain=1.0)
    error = np.abs(image.array[0, :] / E - 1)
    return error[E >= CHECK_LEVEL].max(), error.max()


def makeLinearizer(detector, grid, curve):
    linearizer = Linearizer()
    linearizer.fromDetector(detector)
    linearizer.override = True
    linearizer.hasLinearity = True
    linearizer.linearityUnits = "electron"
    worst = np.zeros(2)
    for amp in detector:
        name = amp.getName()
        centers, values = nodes(grid, curve[int(name)])
        worst = np.maximum(worst, check(centers, values, grid, curve[int(name)]))
        linearizer.linearityType[name] = "Spline"
        linearizer.linearityCoeffs[name] = np.concatenate([centers, values])
        linearizer.inputGain[name] = amp.getGain()
        # Measured range: true and observed levels [e-]; no per-point fit products.
        ok = np.isfinite(curve[int(name)])
        linearizer.inputAbscissa[name] = grid[ok]
        linearizer.inputOrdinate[name] = grid[ok] * np.exp(curve[int(name)][ok] / 100)
        linearizer.inputMask[name] = np.ones(ok.sum(), dtype=bool)
        linearizer.inputGroupingIndex[name] = np.zeros(ok.sum(), dtype=int)
        linearizer.inputNormalization[name] = np.ones(ok.sum())
        for field in ("fitParams", "fitParamsErr", "fitResiduals", "fitResidualsUnmasked",
                      "fitResidualsModel", "linearFit"):
            getattr(linearizer, field)[name] = np.array([])
        linearizer.fitChiSq[name] = np.nan
        linearizer.fitResidualsSigmaMad[name] = np.nan
        linearizer.linearityTurnoff[name] = float(grid[ok][-1])
        linearizer.linearityMaxSignal[name] = float(grid[ok][-1])
    if worst[0] > CHECK_TOLERANCE:
        raise RuntimeError(f"{detector.getName()}: Spline differs from the curve by {worst[0]:.2e} "
                           f"above {CHECK_LEVEL:.0f} e-")
    linearizer.updateMetadata(detector=detector, setDate=True, setCalibId=True, setCalibInfo=True,
                              CALIBDATE=VALID_START, INSTRUME="pfs")
    return linearizer, worst


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("inputDir")
    parser.add_argument("cameras", nargs="*", default=CAMERAS)
    args = parser.parse_args()
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = os.path.join(package, "curated", "pfs", "linearizer")
    camera = loadCamera("S")
    validStart = VALID_START.replace("-", "").replace(":", "")
    for name in args.cameras:
        ccd = "r" + name[1:] if name.startswith("m") else name
        data = np.load(os.path.join(args.inputDir, f"final3_{ccd}.npz"))
        linearizer, worst = makeLinearizer(camera[name], data["grid"], data[CURVE])
        os.makedirs(os.path.join(root, name), exist_ok=True)
        path = os.path.join(root, name, f"{validStart}.yaml")
        linearizer.writeText(path)
        print(f"{name}: {path}, Spline vs curve {worst[0]:.1e} above {CHECK_LEVEL:.0f} e-, "
              f"{worst[1]:.1e} everywhere")


if __name__ == "__main__":
    main()
