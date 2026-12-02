use pyo3::prelude::*;

#[pyfunction]
fn invoke(FA_PARAMETERS) -> FA_RETURN_TYPE {
    FA_CALL
}

#[pymodule]
fn fa_native_template(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(invoke, module)?)?;
    Ok(())
}
