"""Schemas and parameter data extracted from the Zoho CRM v8.0 Find and Merge
OpenAPI specification. Current operation documentation supersedes the embedded
OAS for merge OAuth scopes.

The embedded schema constraints preserve the published types, required fields,
enums and validation keywords. Merge OAuth scope values are exposed separately
from current operation documentation because the embedded OAS scope is stale.
Embedded as data so no YAML parser or JSON-schema library is needed at run time.
"""

from __future__ import annotations

import json

_SPEC = json.loads(r'''
{
 "get_200": {
  "additionalProperties": false,
  "properties": {
   "merge": {
    "items": {
     "additionalProperties": false,
     "properties": {
      "job_id": {
       "maxLength": 50,
       "pattern": "^[0-9]+$",
       "type": "string"
      },
      "status": {
       "enum": [
        "RUNNING",
        "SCHEDULED",
        "COMPLETED",
        "FAILURE"
       ],
       "type": "string"
      }
     },
     "required": [
      "job_id",
      "status"
     ],
     "type": "object"
    },
    "maxItems": 100,
    "type": "array"
   }
  },
  "required": [
   "merge"
  ],
  "type": "object"
 },
 "get_400": {
  "oneOf": [
   {
    "additionalProperties": false,
    "properties": {
     "code": {
      "enum": [
       "INVALID_DATA",
       "INVALID_MODULE",
       "NOT_ALLOWED"
      ],
      "type": "string"
     },
     "details": {
      "additionalProperties": false,
      "properties": {
       "api_name": {
        "maxLength": 100,
        "type": "string"
       },
       "json_path": {
        "maxLength": 200,
        "type": "string"
       },
       "maximum_length": {
        "format": "int32",
        "type": "integer"
       },
       "minimum_length": {
        "format": "int32",
        "type": "integer"
       },
       "resource_path_index": {
        "format": "int32",
        "type": "integer"
       }
      },
      "type": "object"
     },
     "message": {
      "maxLength": 500,
      "type": "string"
     },
     "status": {
      "enum": [
       "error"
      ],
      "type": "string"
     }
    },
    "required": [
     "code",
     "message",
     "status"
    ],
    "type": "object"
   },
   {
    "additionalProperties": false,
    "properties": {
     "merge": {
      "items": {
       "additionalProperties": false,
       "properties": {
        "code": {
         "enum": [
          "MANDATORY_NOT_FOUND",
          "NOT_ALLOWED",
          "INVALID_DATA",
          "DUPLICATE_DATA",
          "DEPENDENT_FIELD_MISSING",
          "LIMIT_EXCEEDED"
         ],
         "type": "string"
        },
        "details": {
         "additionalProperties": false,
         "properties": {
          "MAXIMUM_SIZE": {
           "maxLength": 50,
           "type": "string"
          },
          "api_name": {
           "maxLength": 100,
           "type": "string"
          },
          "data": {
           "items": {
            "additionalProperties": false,
            "properties": {
             "_associated_places": {
              "items": {
               "additionalProperties": false,
               "properties": {
                "resources": {
                 "items": {
                  "additionalProperties": false,
                  "properties": {
                   "id": {
                    "maxLength": 50,
                    "pattern": "^[0-9]+$",
                    "type": "string"
                   },
                   "name": {
                    "maxLength": 200,
                    "type": "string"
                   }
                  },
                  "required": [
                   "id",
                   "name"
                  ],
                  "type": "object"
                 },
                 "maxItems": 50,
                 "type": "array"
                },
                "type": {
                 "maxLength": 100,
                 "type": "string"
                }
               },
               "required": [
                "type",
                "resources"
               ],
               "type": "object"
              },
              "maxItems": 50,
              "type": "array"
             },
             "id": {
              "maxLength": 50,
              "pattern": "^[0-9]+$",
              "type": "string"
             }
            },
            "required": [
             "id"
            ],
            "type": "object"
           },
           "maxItems": 10,
           "type": "array"
          },
          "dependee": {
           "additionalProperties": false,
           "properties": {
            "api_name": {
             "maxLength": 100,
             "type": "string"
            },
            "json_path": {
             "maxLength": 200,
             "type": "string"
            }
           },
           "required": [
            "api_name",
            "json_path"
           ],
           "type": "object"
          },
          "json_path": {
           "maxLength": 200,
           "type": "string"
          },
          "limit_due_to": {
           "items": {
            "additionalProperties": false,
            "properties": {
             "api_name": {
              "maxLength": 100,
              "type": "string"
             },
             "json_path": {
              "maxLength": 200,
              "type": "string"
             }
            },
            "required": [
             "api_name",
             "json_path"
            ],
            "type": "object"
           },
           "maxItems": 20,
           "type": "array"
          },
          "maximum_length": {
           "format": "int32",
           "type": "integer"
          },
          "minimum_length": {
           "format": "int32",
           "type": "integer"
          },
          "resource_path_index": {
           "format": "int32",
           "type": "integer"
          }
         },
         "type": "object"
        },
        "message": {
         "maxLength": 500,
         "type": "string"
        },
        "status": {
         "enum": [
          "error"
         ],
         "type": "string"
        }
       },
       "required": [
        "code",
        "message",
        "status"
       ],
       "type": "object"
      },
      "maxItems": 10,
      "type": "array"
     }
    },
    "required": [
     "merge"
    ],
    "type": "object"
   }
  ]
 },
 "get_parameters": {
  "job_id": {
   "in": "query",
   "required": false,
   "schema": {
    "maxLength": 50,
    "pattern": "^[0-9]+$",
    "type": "string"
   }
  },
  "masterRecordId": {
   "in": "path",
   "required": true,
   "schema": {
    "maxLength": 50,
    "pattern": "^[0-9]+$",
    "type": "string"
   }
  },
  "module": {
   "in": "path",
   "required": true,
   "schema": {
    "enum": [
     "Accounts",
     "Contacts",
     "Leads",
     "Deals",
     "Cases",
     "Campaigns"
    ],
    "type": "string"
   }
  }
 },
 "get_scopes": [
  "ZohoCRM.modules.custom.READ",
  "ZohoCRM.modules.leads.READ",
  "ZohoCRM.modules.contacts.READ",
  "ZohoCRM.modules.accounts.READ",
  "ZohoCRM.modules.potentials.READ",
  "ZohoCRM.modules.vendors.READ"
 ],
 "post_201": {
  "oneOf": [
   {
    "additionalProperties": false,
    "properties": {
     "merge": {
      "items": {
       "oneOf": [
        {
         "additionalProperties": false,
         "properties": {
          "code": {
           "enum": [
            "SUCCESS"
           ],
           "type": "string"
          },
          "details": {
           "additionalProperties": false,
           "properties": {
            "id": {
             "maxLength": 50,
             "pattern": "^[0-9]+$",
             "type": "string"
            }
           },
           "required": [
            "id"
           ],
           "type": "object"
          },
          "message": {
           "maxLength": 500,
           "type": "string"
          },
          "status": {
           "enum": [
            "success"
           ],
           "type": "string"
          }
         },
         "required": [
          "code",
          "details",
          "message",
          "status"
         ],
         "type": "object"
        },
        {
         "additionalProperties": false,
         "properties": {
          "code": {
           "enum": [
            "SCHEDULED"
           ],
           "type": "string"
          },
          "details": {
           "additionalProperties": false,
           "properties": {
            "job_id": {
             "maxLength": 50,
             "pattern": "^[0-9]+$",
             "type": "string"
            }
           },
           "required": [
            "job_id"
           ],
           "type": "object"
          },
          "message": {
           "maxLength": 500,
           "type": "string"
          },
          "status": {
           "enum": [
            "success"
           ],
           "type": "string"
          }
         },
         "required": [
          "code",
          "details",
          "message",
          "status"
         ],
         "type": "object"
        }
       ]
      },
      "maxItems": 1,
      "type": "array"
     }
    },
    "required": [
     "merge"
    ],
    "type": "object"
   }
  ]
 },
 "post_400": {
  "oneOf": [
   {
    "additionalProperties": false,
    "properties": {
     "code": {
      "enum": [
       "INVALID_DATA",
       "INVALID_MODULE",
       "NOT_ALLOWED"
      ],
      "type": "string"
     },
     "details": {
      "additionalProperties": false,
      "properties": {
       "api_name": {
        "maxLength": 100,
        "type": "string"
       },
       "json_path": {
        "maxLength": 200,
        "type": "string"
       },
       "maximum_length": {
        "format": "int32",
        "type": "integer"
       },
       "minimum_length": {
        "format": "int32",
        "type": "integer"
       },
       "resource_path_index": {
        "format": "int32",
        "type": "integer"
       }
      },
      "type": "object"
     },
     "message": {
      "maxLength": 500,
      "type": "string"
     },
     "status": {
      "enum": [
       "error"
      ],
      "type": "string"
     }
    },
    "required": [
     "code",
     "message",
     "status"
    ],
    "type": "object"
   },
   {
    "additionalProperties": false,
    "properties": {
     "merge": {
      "items": {
       "additionalProperties": false,
       "properties": {
        "code": {
         "enum": [
          "MANDATORY_NOT_FOUND",
          "NOT_ALLOWED",
          "INVALID_DATA",
          "DUPLICATE_DATA",
          "DEPENDENT_FIELD_MISSING",
          "LIMIT_EXCEEDED"
         ],
         "type": "string"
        },
        "details": {
         "additionalProperties": false,
         "properties": {
          "MAXIMUM_SIZE": {
           "maxLength": 50,
           "type": "string"
          },
          "api_name": {
           "maxLength": 100,
           "type": "string"
          },
          "data": {
           "items": {
            "additionalProperties": false,
            "properties": {
             "_associated_places": {
              "items": {
               "additionalProperties": false,
               "properties": {
                "resources": {
                 "items": {
                  "additionalProperties": false,
                  "properties": {
                   "id": {
                    "maxLength": 50,
                    "pattern": "^[0-9]+$",
                    "type": "string"
                   },
                   "name": {
                    "maxLength": 200,
                    "type": "string"
                   }
                  },
                  "required": [
                   "id",
                   "name"
                  ],
                  "type": "object"
                 },
                 "maxItems": 50,
                 "type": "array"
                },
                "type": {
                 "maxLength": 100,
                 "type": "string"
                }
               },
               "required": [
                "type",
                "resources"
               ],
               "type": "object"
              },
              "maxItems": 50,
              "type": "array"
             },
             "id": {
              "maxLength": 50,
              "pattern": "^[0-9]+$",
              "type": "string"
             }
            },
            "required": [
             "id"
            ],
            "type": "object"
           },
           "maxItems": 10,
           "type": "array"
          },
          "dependee": {
           "additionalProperties": false,
           "properties": {
            "api_name": {
             "maxLength": 100,
             "type": "string"
            },
            "json_path": {
             "maxLength": 200,
             "type": "string"
            }
           },
           "required": [
            "api_name",
            "json_path"
           ],
           "type": "object"
          },
          "json_path": {
           "maxLength": 200,
           "type": "string"
          },
          "limit_due_to": {
           "items": {
            "additionalProperties": false,
            "properties": {
             "api_name": {
              "maxLength": 100,
              "type": "string"
             },
             "json_path": {
              "maxLength": 200,
              "type": "string"
             }
            },
            "required": [
             "api_name",
             "json_path"
            ],
            "type": "object"
           },
           "maxItems": 20,
           "type": "array"
          },
          "maximum_length": {
           "format": "int32",
           "type": "integer"
          },
          "minimum_length": {
           "format": "int32",
           "type": "integer"
          },
          "resource_path_index": {
           "format": "int32",
           "type": "integer"
          }
         },
         "type": "object"
        },
        "message": {
         "maxLength": 500,
         "type": "string"
        },
        "status": {
         "enum": [
          "error"
         ],
         "type": "string"
        }
       },
       "required": [
        "code",
        "message",
        "status"
       ],
       "type": "object"
      },
      "maxItems": 10,
      "type": "array"
     }
    },
    "required": [
     "merge"
    ],
    "type": "object"
   }
  ]
 },
 "post_parameters": {
  "feature": {
   "in": "query",
   "required": false,
   "schema": {
    "enum": [
     "web_record_approval"
    ],
    "type": "string"
   }
  },
  "masterRecordId": {
   "in": "path",
   "required": true,
   "schema": {
    "maxLength": 50,
    "pattern": "^[0-9]+$",
    "type": "string"
   }
  },
  "module": {
   "in": "path",
   "required": true,
   "schema": {
    "enum": [
     "Accounts",
     "Contacts",
     "Leads",
     "Deals",
     "Cases",
     "Campaigns"
    ],
    "type": "string"
   }
  }
 },
 "post_scopes": [
  "ZohoCRM.modules.custom.CREATE",
  "ZohoCRM.modules.leads.CREATE",
  "ZohoCRM.modules.contacts.CREATE",
  "ZohoCRM.modules.accounts.CREATE",
  "ZohoCRM.modules.potentials.CREATE",
  "ZohoCRM.modules.vendors.CREATE"
 ],
 "provenance": {
  "api_path": "/{module}/{masterRecordId}/actions/merge",
  "commit": "389119cd5e812e0e01076ca723b0ce6490f3dbdd",
  "openapi": "3.1.0",
  "operations": {
   "GET": "getMergeJobStatus",
   "POST": "mergeRecords"
  },
  "path": "v8.0/find_and_merge/find_and_merge.yaml",
  "repository": "https://github.com/zoho/crm-oas",
  "sha256": "c8fd9633b8055d037e83c611c97dd280dd942f8ceecb5372cfb25e7968fdb8cf"
 },
 "request_body": {
  "additionalProperties": false,
  "properties": {
   "merge": {
    "items": {
     "additionalProperties": false,
     "properties": {
      "data": {
       "items": {
        "additionalProperties": false,
        "properties": {
         "_fields": {
          "items": {
           "additionalProperties": false,
           "properties": {
            "_data": {
             "oneOf": [
              {
               "items": {
                "additionalProperties": false,
                "properties": {
                 "id": {
                  "maxLength": 50,
                  "pattern": "^[0-9]+$",
                  "type": "string"
                 }
                },
                "required": [
                 "id"
                ],
                "type": "object"
               },
               "maxItems": 50,
               "type": "array"
              },
              {
               "type": "null"
              }
             ]
            },
            "api_name": {
             "maxLength": 100,
             "type": "string"
            }
           },
           "required": [
            "api_name"
           ],
           "type": "object"
          },
          "maxItems": 100,
          "type": "array"
         },
         "id": {
          "maxLength": 50,
          "pattern": "^[0-9]+$",
          "type": "string"
         }
        },
        "required": [
         "id"
        ],
        "type": "object"
       },
       "maxItems": 2,
       "minItems": 1,
       "type": "array"
      },
      "master_record_fields": {
       "items": {
        "additionalProperties": false,
        "properties": {
         "_data": {
          "oneOf": [
           {
            "items": {
             "additionalProperties": false,
             "properties": {
              "id": {
               "maxLength": 50,
               "pattern": "^[0-9]+$",
               "type": "string"
              }
             },
             "required": [
              "id"
             ],
             "type": "object"
            },
            "maxItems": 50,
            "type": "array"
           },
           {
            "type": "null"
           }
          ]
         },
         "api_name": {
          "maxLength": 100,
          "type": "string"
         }
        },
        "required": [
         "api_name"
        ],
        "type": "object"
       },
       "maxItems": 100,
       "type": "array"
      }
     },
     "required": [
      "data"
     ],
     "type": "object"
    },
    "maxItems": 1,
    "type": "array"
   }
  },
  "required": [
   "merge"
  ],
  "type": "object"
 }
}
''')

SPEC_PROVENANCE = _SPEC["provenance"]
POST_PARAMETERS = _SPEC["post_parameters"]
GET_PARAMETERS = _SPEC["get_parameters"]
# The current operation docs specify WRITE/ALL and READ/ALL. The embedded OAS
# still says CREATE for merge POST scopes, so its scope values are superseded.
_DOCUMENTED_SCOPE_MODULES = ("custom", "leads", "contacts", "accounts", "potentials", "vendors")
POST_SCOPES = tuple(
    f"ZohoCRM.modules.{module}.{scope}"
    for module in _DOCUMENTED_SCOPE_MODULES
    for scope in ("WRITE", "ALL")
)
GET_SCOPES = tuple(
    f"ZohoCRM.modules.{module}.{scope}"
    for module in _DOCUMENTED_SCOPE_MODULES
    for scope in ("READ", "ALL")
)
REQUEST_BODY_SCHEMA = _SPEC["request_body"]
POST_201_SCHEMA = _SPEC["post_201"]
POST_400_SCHEMA = _SPEC["post_400"]
GET_200_SCHEMA = _SPEC["get_200"]
GET_400_SCHEMA = _SPEC["get_400"]
MODULE_ENUM = tuple(POST_PARAMETERS["module"]["schema"]["enum"])
