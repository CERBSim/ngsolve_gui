"""Inspectors for ngsolve and netgen objects."""

import ngsolve as ngs
from netgen import occ

from . import Entry, register_inspector, register_memory


def _space(fes):
    return fes.type or type(fes).__name__


def _mesh(name, mesh):
    regions, counts = (), ()
    for kind, label, names in (("material", "materials", mesh.GetMaterials()),
                               ("boundary", "boundaries", mesh.GetBoundaries())):
        indices = {}
        for i, n in enumerate(names):
            indices.setdefault(n, []).append(i)
        regions += tuple((kind, tuple(ii), n) for n, ii in indices.items())
        counts += ((label, len(indices)),)
    return Entry(name, "Mesh", "mdi-vector-triangle",
                 (("dimension", mesh.dim), ("elements", mesh.ne), ("vertices", mesh.nv),
                  ("facets", mesh.nfacet), *counts),
                 regions, drawable=True, mesh_id=id(mesh), target=True)


def _components(n):
    return tuple((f".components[{i}]", ("components", i)) for i in range(n))


def _fes(name, fes):
    details = (("type", _space(fes)), ("mesh", f"{fes.mesh.dim}D mesh", fes.mesh),
               ("order", fes.globalorder), ("ndof", fes.ndof),
               ("free dofs", fes.FreeDofs().NumSet()), ("dim", fes.dim),
               ("complex", fes.is_complex))
    parts = ()
    if isinstance(fes, ngs.ProductSpace):
        details += (("components", len(fes.components)),)
        parts = _components(len(fes.components))
    return Entry(name, "Space", "mdi-shape-outline", details, parts=parts)


_DERIVATIVES = {"curl": ngs.curl, "div": ngs.div, "grad": ngs.grad}
# evaluate pointwise but are traces or for forms only
_NOT_DRAWN = ("dual", "boundary", "normal", "tangential", "component", "_old")


def apply_operator(gf, op):
    """Evaluated from the volume also on boundary elements, where ngsolve
    gives the surface operator (the tangential gradient)."""
    cf = _DERIVATIVES[op](gf) if op in _DERIVATIVES else gf.Operator(op)
    return ngs.BoundaryFromVolumeCF(cf)


def _operators(gf):
    """Operators of ``gf`` that evaluate in the volume, the derivatives first."""
    mesh = gf.space.mesh
    el = mesh[ngs.ElementId(ngs.VOL, 0)]
    pnts = [mesh[v].point for v in el.vertices]
    mip = mesh(*(sum(c) / len(pnts) for c in zip(*pnts)))
    names = list(_DERIVATIVES) + [o for o in gf.Operators() if o.lower() not in _DERIVATIVES
                                  and not any(n in o for n in _NOT_DRAWN)]
    ops = []
    for op in names:
        try:
            apply_operator(gf, op)(mip)
        except Exception:
            continue
        ops.append(op)
    return tuple(ops)


def _gf(name, gf):
    fes = gf.space
    details = (("space", _space(fes), fes), ("mesh", f"{fes.mesh.dim}D mesh", fes.mesh),
               ("order", fes.globalorder), ("ndof", fes.ndof),
               ("dim", gf.dim), ("complex", fes.is_complex))
    if len(gf.components):
        details += (("components", len(gf.components)),)
    if len(gf.vecs) > 1:
        details += (("multidim", len(gf.vecs)),)
    return Entry(name, "GridFunction", "mdi-function-variant", details, drawable=True,
                 on_mesh=True, mesh_id=id(fes.mesh), parts=_components(len(gf.components)),
                 operators=_operators(gf) if fes.mesh.ne else ())


def _bf(name, bf):
    try:
        nze = bf.mat.nze
    except TypeError:
        nze = None
    details = (("space", _space(bf.space), bf.space), ("ndof", bf.space.ndof),
               ("nonzeros", "not assembled" if nze is None else nze))
    return Entry(name, "BilinearForm", "mdi-matrix", details)


# column vector in the style of mdi-matrix (svg path, Quasar renders it as an icon)
_VECTOR_ICON = ("M5,2H9V4H7V20H9V22H5V2M19,2V22H15V20H17V4H15V2H19M11.5,5H12.5V10H13.5V11H10.5V10"
                "H11.5V6L10.5,6.5V5.5L11.5,5M12,13C13.1,13 14,14.34 14,16C14,17.66 13.1,19 12,19"
                "C10.9,19 10,17.66 10,16C10,14.34 10.9,13 12,13M12,14C11.45,14 11,14.9 11,16"
                "C11,17.1 11.45,18 12,18C12.55,18 13,17.1 13,16C13,14.9 12.55,14 12,14Z")


def _lf(name, lf):
    return Entry(name, "LinearForm", _VECTOR_ICON,
                 (("space", _space(lf.space), lf.space), ("ndof", lf.space.ndof)))


def _region(name, region):
    mask = region.Mask()
    vb = str(region.VB()).split(".")[-1]
    return Entry(name, "Region", "mdi-select-group",
                 (("type", vb), ("mesh", f"{region.mesh.dim}D mesh", region.mesh),
                  ("regions", mask.NumSet()), ("of", len(mask))),
                 drawable=True, mesh_id=id(region.mesh),
                 target=vb == "VOL" or (vb == "BND" and region.mesh.dim == 3))


def _geometry(name, geo):
    shape = geo.shape if isinstance(geo, occ.OCCGeometry) else geo
    counts = (("solids", len(shape.solids)), ("faces", len(shape.faces)),
              ("edges", len(shape.edges)), ("vertices", len(shape.vertices)))
    return Entry(name, "Geometry", "mdi-cube-outline", counts, drawable=True)


def _cf(name, cf):
    return Entry(name, "Function", "mdi-function",
                 (("dim", cf.dim), ("complex", cf.is_complex)), on_mesh=True)


_TYPES = (
    (ngs.Mesh, _mesh),
    (ngs.FESpace, _fes),
    (ngs.GridFunction, _gf),
    (ngs.BilinearForm, _bf),
    (ngs.LinearForm, _lf),
    (ngs.Region, _region),
    ((occ.OCCGeometry, occ.TopoDS_Shape), _geometry),
    (ngs.CoefficientFunction, _cf),
)


@register_inspector
def inspect_ngsolve(name, obj):
    if any(getattr(m, name, None) is obj for m in (ngs, occ)):
        return None
    if isinstance(obj, ngs.comp.ProxyFunction):
        return None
    for types, fn in _TYPES:
        if isinstance(obj, types):
            return fn(name, obj)
    return None


_BYTES_PER_ELEMENT = 300   # netgen and ngsolve mesh with topology, measured


def _ram(obj):
    if isinstance(obj, ngs.Mesh):
        return obj.ne * _BYTES_PER_ELEMENT
    if isinstance(obj, ngs.GridFunction):
        return sum(v.size for v in obj.vecs) * (16 if obj.space.is_complex else 8)
    if isinstance(obj, (ngs.FESpace, ngs.BilinearForm, ngs.LinearForm)):
        return sum(m[1] for m in obj.__memory__)
    return None


def _vram(obj):
    """Bytes of the GPU buffers of the views of obj: the shared buffers of a
    mesh, the function values of a drawn function and its components."""
    from ngsolve_webgpu.cf import FunctionData
    from ngsolve_webgpu.mesh import shared_mesh_buffers
    from webgpu.utils import gpu_bytes, gpu_owners

    if isinstance(obj, ngs.Mesh):
        return gpu_bytes(*shared_mesh_buffers(obj))
    ids, parts = {id(obj)}, [obj]
    while parts:   # drawn components count as the function
        part = parts.pop()
        if isinstance(part, ngs.GridFunction):
            ids.update(id(c) for c in part.components)
            parts.extend(part.components)
    data = [d for d in gpu_owners() if isinstance(d, FunctionData) and id(d.cf) in ids]
    return gpu_bytes(*({k: v for k, v in vars(d).items() if k != "mesh_data"} for d in data))


@register_memory
def memory_ngsolve(obj):
    if not isinstance(obj, (ngs.Mesh, ngs.FESpace, ngs.GridFunction, ngs.BilinearForm,
                            ngs.LinearForm, ngs.CoefficientFunction)):
        return None
    return _ram(obj), _vram(obj)


def region_marks(mesh, kind, indices):
    """``{pick kind: region indices}`` that show the regions ``indices`` of
    ``kind``; a material of a 3D mesh also marks its boundary faces."""
    if mesh.dim == 2:
        return {"surface": indices} if kind == "material" else {"segment": indices}
    if kind == "boundary":
        return {"surface": indices}
    nrs = {i + 1 for i in indices}
    faces = tuple(i for i, fd in enumerate(mesh.ngmesh.FaceDescriptors())
                  if fd.domin in nrs or fd.domout in nrs)
    return {"volume": indices, "clipping": indices, "surface": faces}
