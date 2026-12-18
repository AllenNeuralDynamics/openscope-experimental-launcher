Parameter Files
===============

JSON parameter files define experiment-specific configuration merged with rig config and runtime prompts.

Core Keys
---------

``launcher`` (required when using ``run_launcher.py``)
   Which launcher implementation to use. Valid values: ``base``, ``bonsai``, ``matlab``, ``python``.
   This selects the corresponding ``run_from_params`` entrypoint.

``script_path`` (required)
   Path to executable / script (Python, MATLAB, Bonsai, etc.).

``output_root_folder`` (optional)
   Base folder for session output; if omitted uses rig config default.

``subject_id`` / ``user_id`` (optional)
   Prompted if missing.

``pre_acquisition_pipeline`` / ``post_acquisition_pipeline`` (optional)
   Ordered pipeline definitions. Entries can be simple launcher-module names or structured objects containing
   ``module_type``, ``module_path``, and ``module_parameters``. See :ref:`Pipeline Entry Schema <pipeline-entry-schema>`
   in :doc:`modules` for details.

``participant_id`` / ``synchronization_defaults`` (optional)
   Configure named cross-launcher checkpoints. Identity is declared once per launcher; module entries provide named rendezvous
   points and may override participant subsets or policies. The startup session-sync handshake validates the complete checkpoint
   graph before acquisition. See :ref:`Cross-Launcher Checkpoints <cross-launcher-checkpoints>` in :doc:`modules`.

Placeholders
------------

Inject rig config values into ``script_parameters``:

``{rig_param:COM_port}``

Basic Example
-------------

.. code-block:: json

    {
       "subject_id": "mouse_001",
       "user_id": "operator",
       "script_path": "C:/tasks/run_task.py",
       "output_root_folder": "D:/OpenScopeData",
       "script_parameters": {
          "PortName": "{rig_param:COM_port}",
          "RecordCameras": "{rig_param:RecordCameras}"
       },
       "pre_acquisition_pipeline": ["mouse_weight_pre_prompt"],
          "post_acquisition_pipeline": ["experiment_notes_finalize"]
    }

MATLAB Shared Engine Example
----------------------------

The launcher connects to an already shared MATLAB Engine session. A minimal
parameter file looks like:

.. code-block:: json
    :caption: params/matlab_local_test_params.json

    {
       "launcher": "matlab",
       "subject_id": "test_mouse_local",
       "user_id": "local_operator",
       "output_root_folder": "C:/OpenScopeLocalSessions",
      "matlab_engine_name": "slap2_launcher",
      "matlab_entrypoint": "slap2_launcher",
       "script_parameters": {
          "rig_description_path": "C:/RigConfig/currentRigDescription.json"
       }
    }

Before launching, start MATLAB, add the launchers directory to the path, and
share the engine:

.. code-block:: matlab

   addpath('C:/BonsaiDataPredictiveProcessing/openscope-experimental-launcher/src/openscope_experimental_launcher/launchers')
   slap2_launcher('slap2_launcher')

Git Repository Support (Optional)
---------------------------------

``repository_url`` / ``repository_commit_hash`` / ``local_repository_path`` allow cloning & pinning code; omitted for purely local workflows.

Runtime Data Collection (Optional)
----------------------------------

``collect_mouse_runtime_data``: boolean enabling weight prompts.
``protocol_id``: list of identifiers.
``mouse_platform_name`` / ``active_mouse_platform``: platform metadata.

Script Parameters
-----------------

Arbitrary key-value pairs passed to the underlying process. Booleans preserved; launcher performs placeholder expansion before invocation.

For MATLAB workflows these values become name/value arguments appended after
the session folder. The launcher automatically sends ``slap2_launcher('execute',
<session_folder>, ...)`` so you usually do not need to provide
``matlab_entrypoint_args``. Supply rig-dependent information (for example,
``{"rig_description_path": "{rig_param:rig_description_path}"}``) so the
SLAP2 UI can pre-select the correct rig without additional prompts.
Inside MATLAB the ``execute`` helper always calls the built-in ``slap2``
function, so no additional acquisition-function parameter is required.

Session Output
--------------

Launcher creates a timestamped session folder under ``output_root_folder`` containing a ``launcher_metadata`` directory with:

* processed_parameters.json
* end_state.json
* debug_state.json (only if crash)

Post-acquisition tools use these files to finalize, archive, and upload the session.

Automatic SLAP2 Upload
----------------------

The normal production entry relies on the rig's ``AIND_TRANSFER_USER_EMAIL``
and the on-prem package's processing defaults:

.. code-block:: json

   {
      "module_type": "launcher_module",
      "module_path": "slap2_uploader",
      "on_failure": "abort",
      "module_parameters": {
         "automatic_upload": true,
         "upload_session_dir": "//server/archive/{subject_id}/{session_uuid}"
      }
   }

Only experiment-specific overrides need to be included. They are passed to
``slap2_onprem_handling`` rather than interpreted by the launcher:

.. code-block:: json

   {
      "module_parameters": {
         "automatic_upload": true,
         "upload_script_args": {
            "test_upload": true,
            "validate_request": true,
            "user_email": "operator@alleninstitute.org"
         },
         "upload_transfer_settings": {
            "run_params": {
               "named_parameters": {"peakth": 7}
            },
            "capture_settings": {
               "custom_metadata": {"workflow": "online-upload"}
            }
         }
      }
   }

``upload_script_args`` is an optional mapping of keyword arguments forwarded
directly to ``slap2_onprem_handling.upload_slap2.upload_session``. This mapping
is intentionally open-ended so arguments added by newer supported on-prem
versions do not require launcher changes. It cannot override the launcher-owned
``session_path``, ``subject_id``, ``session_datetime``, or
``upload_transfer_settings`` arguments; unsupported keys are rejected by the
installed on-prem function when called.
Use ``dry_run`` for no-network request inspection, or combine ``test_upload``
with ``validate_request`` to validate against the development service without
creating a job. The legacy module-level ``user_email`` remains supported, but
must not also appear in ``upload_script_args``.

``upload_transfer_settings`` may instead be a JSON file path. Relative paths
are resolved from the directory containing the original parameter pack. Its
contents are partial overrides recursively merged over the on-prem package's
defaults, and can select either a Code Ocean capsule or pipeline.

Pipeline ordering and failure policy determine when this module runs. A strict
workflow places it after a synchronized ``session_archiver`` configured with
``"on_failure": "abort"``; an operator-controlled workflow may deliberately
continue after an earlier failure. The uploader itself does not interpret
acquisition or archiver status. The upload log is written to
``launcher_metadata/upload.log`` in ``upload_session_dir``. Success means the
transfer service accepted the job, not that transfer or Code Ocean processing
has completed; no ongoing status is polled.

Reference
---------

See ``BaseLauncher._expand_rig_param_placeholders`` and ``BaseLauncher.save_end_state`` for implementation details.