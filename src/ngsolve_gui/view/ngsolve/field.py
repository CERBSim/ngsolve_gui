"""FieldSource: a CoefficientFunction on a mesh as the field (and the
deformation) of a view."""

import ngsolve as ngs
from ngapp.components import batch
from ngsolve_webgpu.cf import FunctionData
from ngsolve_webgpu.mesh import MeshData

from ..core.part import Part
from .frames import FrameData


def default_order(cf):
    if isinstance(cf, ngs.GridFunction):
        return min(2, cf.space.globalorder)
    return 2


def resolve_deformation(deform, cf, mesh_dim):
    """The ``deformation`` Draw argument as a 3D displacement CF or None;
    True deforms by the field itself."""
    if deform is None or deform is False:
        return None
    if deform is True:
        deform = cf
    if not isinstance(deform, ngs.CoefficientFunction):
        print(f"Warning: ignoring deformation of type {type(deform).__name__}")
        return None
    # FacetFESpace functions can't be evaluated inside elements
    if isinstance(deform, ngs.GridFunction) and isinstance(deform.space, ngs.FacetFESpace):
        return None
    if deform.dim == 3:
        return deform
    if deform.dim == 2:
        return ngs.CF((deform[0], deform[1], 0))
    if deform.dim == 1 and mesh_dim < 3:
        return ngs.CF((0, 0, deform))
    print(f"Warning: cannot use a {deform.dim}-dimensional field as deformation "
          f"on a {mesh_dim}d mesh")
    return None


def derived_quantities(cf):
    """Scalars derived from a real 2x2 or 3x3 matrix field by name. Principal
    values, von Mises and max shear are of the symmetric part; von Mises of
    a 2x2 tensor assumes plane stress."""
    dims = tuple(cf.dims)
    if cf.is_complex or len(dims) != 2 or dims[0] != dims[1] or dims[0] not in (2, 3):
        return {}
    d = dims[0]
    sym = ngs.Sym(cf)
    eig = sym.Eig()
    lam = [eig[d * d + i] for i in range(d)]   # not sorted
    big, small = lam[0], lam[0]
    for e in lam[1:]:
        big, small = ngs.IfPos(e - big, e, big), ngs.IfPos(small - e, e, small)
    lam = [small, sum(lam) - big - small, big] if d == 3 else [small, big]
    if d == 3:
        dev = sym - ngs.Trace(sym) / 3 * ngs.Id(3)
        von_mises = ngs.sqrt(1.5 * ngs.InnerProduct(dev, dev))
    else:
        a, b, c = sym[0, 0], sym[0, 1], sym[1, 1]
        von_mises = ngs.sqrt(a * a - a * c + c * c + 3 * b * b)
    return {
        "trace": ngs.Trace(cf),
        "det": ngs.Det(cf),
        "von Mises": von_mises,
        "λ max": lam[-1],
        **({"λ mid": lam[1]} if d == 3 else {}),
        "λ min": lam[0],
        "max shear": (lam[-1] - lam[0]) / 2,
        "|skew|": ngs.Norm(ngs.Skew(cf)),
    }


class FieldSource(Part):
    """Sets the data of the ``field`` and ``deformation`` parts from a CF.
    Without a ``deformation`` argument a scalar field on a 1D or 2D mesh
    deforms the mesh by its value. Shows a derived quantity of the field
    (``derived_quantities``) when the field part asks for one."""

    key = "source"
    requires = ("mesh", "field")

    def __init__(self, cf, region_or_mesh, **options):
        super().__init__()
        self.region_or_mesh = region_or_mesh
        self.mesh = region_or_mesh.mesh if isinstance(region_or_mesh, ngs.Region) else region_or_mesh
        self._initial = (cf, options)

    def attach(self, view):
        super().attach(view)
        self.context = view.part("mesh")
        self.frames = view.part("frames")
        cf, options = self._initial
        self.set_cf(cf, **options)
        self.effect(self._push_quantity)

    def set_cf(self, cf, order=None, labels=None, deformation=None,
               deformation_order=None, **_):
        """Show another CF (the retarget of the view)."""
        if labels is not None and len(labels) != cf.dim:
            print(f"Warning: ignoring {len(labels)} component labels for a {cf.dim}-component field")
            labels = None
        dims = tuple(cf.dims)
        if labels is None and len(dims) == 2 and dims[0] == dims[1] and dims[0] <= 3:
            labels = [a + b for a in "xyz"[:dims[0]] for b in "xyz"[:dims[0]]]
        self.cf = cf
        self.order = order or default_order(cf)
        data = self._function_data(self.context.base_data, cf, order=self.order,
                                   component_labels=labels)
        if deformation is None and cf.dim == 1 and self.mesh.dim < 3:
            deformation = True
        self.vector_cf = None
        vectors = None
        if cf.dim == self.mesh.dim and cf.dim > 1:
            self.vector_cf = cf if cf.dim == 3 else ngs.CF((cf[0], cf[1], 0))
            vectors = data if cf.dim == 3 else self._function_data(
                self.context.base_data, self.vector_cf, order=self.order)
        deform = resolve_deformation(deformation, cf, self.mesh.dim)
        self.deformation_cf = deform
        if self.frames is not None:
            self.frames.set_functions(cf, deform)
        deform_data = None
        if deform is not None:
            deform_data = self._function_data(MeshData(self.region_or_mesh), deform,
                                       order=deformation_order or self.order)
        self._data, self._vectors = data, vectors
        self._quantities, self._derived = derived_quantities(cf), {}
        field = self.view.part("field")
        with batch():
            part = self.view.part("deformation")
            if part is not None:
                part.set_data(deform_data)
            field.quantities.value = tuple(self._quantities)
            field.quantity.value = None
            field.set_data(data, vectors)
            if self.view.draws:
                self.context.changed()

    def _function_data(self, *args, **kwargs):
        if self.frames is None:
            return FunctionData(*args, **kwargs)
        return FrameData(self.frames, *args, **kwargs)

    def _push_quantity(self):
        """The chosen derived quantity as the field data, evaluated on first use."""
        field = self.view.part("field")
        name = field.quantity.value
        data = self._data
        if name in self._quantities:
            if name not in self._derived:
                self._derived[name] = self._function_data(self.context.base_data, self._quantities[name],
                                                   order=self.order, component_labels=[name])
            data = self._derived[name]
        if field.data.value is not data:
            field.set_data(data, self._vectors)
