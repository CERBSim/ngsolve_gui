import pickle

import netgen.occ as ngocc
import ngsolve as ngs


def _pickled(obj):
    def write(path):
        with open(path, "wb") as f:
            pickle.dump(obj, f)
    return write


def exporter(obj, mesh=None):
    """(extension, write(path)) of the file obj is exported as, in a format
    the file loader reads back; None if obj has none. A coefficient function
    is pickled together with its mesh"""
    if isinstance(obj, ngs.GridFunction):
        return ".pkl", _pickled(obj)
    if isinstance(obj, ngs.CoefficientFunction) and mesh is not None:
        return ".pkl", _pickled((obj, mesh))
    if isinstance(obj, ngs.Region):
        obj = obj.mesh
    if isinstance(obj, ngs.Mesh):
        return ".vol.gz", obj.ngmesh.Save
    if isinstance(obj, ngocc.OCCGeometry):
        return ".step", obj.shape.WriteStep
    if isinstance(obj, ngocc.TopoDS_Shape):
        return ".step", obj.WriteStep
    return None
